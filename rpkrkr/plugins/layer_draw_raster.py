"""Portable rendering for the layerExDraw paths and paint definitions."""

from bisect import bisect_right
from itertools import chain
import math
import struct

from ..tjs import layer_pixels_native
from .agg_raster import _clip_polygon, _coverage_spans, _subpixel
from .agg_svg_geometry import _affine
from .agg_svg_raster import _curve_inner, _stroke_outline


IDENTITY = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
EMPTY_RECT = (0.0, 0.0, 0.0, 0.0)


def point(matrix, value):
    a, b, c, d, x, y = matrix
    return complex(a * value.real + c * value.imag + x, b * value.real + d * value.imag + y)


def inverse(matrix):
    a, b, c, d, x, y = matrix
    det = a * d - b * c
    if det and math.isfinite(det):
        return d / det, -b / det, -c / det, a / det, (c * y - d * x) / det, (b * x - a * y) / det


def rotation(degrees):
    def single(number):
        return struct.unpack("<f", struct.pack("<f", number))[0]

    radians = single(single(degrees) * math.pi / 180)
    sine, cosine = single(math.sin(radians)), single(math.cos(radians))
    return cosine, sine, -sine, cosine, 0.0, 0.0


def translation(x, y):
    return 1.0, 0.0, 0.0, 1.0, x, y


def rectangle(rect):
    x, y, w, h = rect
    return (complex(x, y), complex(x + w, y), complex(x + w, y + h), complex(x, y + h))


def bounds(vertices):
    vertices = tuple(vertices)
    if not vertices:
        return EMPTY_RECT
    left = min(p.real for p in vertices)
    top = min(p.imag for p in vertices)
    return left, top, max(p.real for p in vertices) - left, max(p.imag for p in vertices) - top


def union(a, b):
    return bounds((*rectangle(a), *rectangle(b)))


def rgba(argb):
    return argb >> 16 & 255, argb >> 8 & 255, argb & 255, argb >> 24 & 255


def _curve(points, offset, count, tension, closed):
    size = len(points)
    if size < (3 if closed else 2) or offset < 0 or count < 1 or offset + count > size - int(not closed):
        return []
    for i in range(offset, offset + count):
        a, b = points[i], points[(i + 1) % size]
        before = points[(i - 1) % size if closed else max(0, i - 1)]
        after = points[(i + 2) % size if closed else min(size - 1, i + 2)]
        yield a, a + (b - before) * (tension / 3), b - (after - a) * (tension / 3), b


def _arc(x, y, w, h, start, sweep):
    if w <= 0 or h <= 0 or sweep == 0:
        return
    sweep = max(-360, min(360, sweep))
    count = math.ceil(abs(sweep) / 90)
    step = math.radians(sweep / count)
    start = math.radians(start % 360)
    center = complex(x + w / 2, y + h / 2)

    def scale(p):
        return center + complex(p.real * w / 2, p.imag * h / 2)

    for i in range(count):
        left, right = start + step * i, start + step * (i + 1)
        a, b = complex(math.cos(left), math.sin(left)), complex(math.cos(right), math.sin(right))
        handle = 4 / 3 * math.tan(step / 4) * 1j
        yield tuple(map(scale, (a, a * (1 + handle), b * (1 - handle), b)))


def paths(commands, scale):
    figures = []
    vertices = []

    def finish(closed=False):
        nonlocal vertices
        if vertices:
            figures.append((vertices, closed))
            vertices = []

    def append(segment, curve=False):
        if not vertices or abs(vertices[-1] - segment[0]) > 1e-12:
            vertices.append(segment[0])
        if curve:
            vertices.extend(_curve_inner(segment, (0.2 / scale) ** 2, 0))
            vertices.append(segment[-1])
        else:
            vertices.extend(segment[1:])

    for kind, args in commands:
        if kind in ("startFigure", "closeFigure"):
            finish(kind == "closeFigure")
        elif kind in ("drawRectangle", "drawRectangles"):
            finish()
            for rect in (args[0] if kind == "drawRectangles" else (args,)):
                if rect[2] > 0 and rect[3] > 0:
                    figures.append((list(rectangle(rect)), True))
        elif kind in ("drawArc", "drawEllipse", "drawPie"):
            x, y, w, h = args[:4]
            if kind != "drawArc":
                finish()
            if kind == "drawPie" and w > 0 and h > 0 and args[5] and abs(args[5]) < 360:
                vertices.append(complex(x + w / 2, y + h / 2))
            for segment in _arc(x, y, w, h, *(args[4:] if kind != "drawEllipse" else (0, 360))):
                append(segment, True)
            if kind != "drawArc":
                finish(True)
        elif kind in ("drawLine", "drawLines", "drawPolygon"):
            data = args if kind == "drawLine" else args[0]
            if kind == "drawLine":
                data = (data[:2], data[2:])
            points = tuple(complex(*p) for p in data)
            closed = kind == "drawPolygon"
            if closed:
                finish()
            if len(points) >= (3 if closed else 2):
                append(points)
            if closed:
                finish(True)
        else:
            if kind in ("drawBezier", "drawBeziers"):
                data = tuple(zip(args[::2], args[1::2])) if kind == "drawBezier" else args[0]
                points = tuple(complex(*p) for p in data)
                if len(points) >= 4 and len(points) % 3 == 1:
                    for i in range(0, len(points) - 1, 3):
                        append(points[i:i + 4], True)
                continue
            points = tuple(complex(*p) for p in args[0])
            closed = kind.startswith("drawClosed")
            if closed:
                finish()
            if kind == "drawCurve3":
                offset, count, tension = args[1:]
            else:
                offset, count = 0, len(points) - int(not closed)
                tension = args[1] if len(args) > 1 else 0.5
            for segment in _curve(points, offset, count, tension, closed):
                append(segment, True)
            if closed:
                finish(True)
    finish()
    return figures


def _dash_segments(vertices, closed, pen):
    style = pen.get("dashStyle", 0)
    width = max(1e-6, abs(pen["width"]))
    pattern = {0: (), 1: (3, 1), 2: (1, 1), 3: (3, 1, 1, 1), 4: (3, 1, 1, 1, 1, 1)}
    lengths = tuple(value * width for value in (pattern.get(style, ()) if isinstance(style, int) else style))
    if not lengths or min(lengths) < 1e-4:
        yield vertices, closed
        return
    sequence = vertices + vertices[:1] if closed else vertices
    if sum(abs(end - start) for start, end in zip(sequence, sequence[1:])) / sum(lengths) > 131072:
        # Below this relative period, individual dashes are not useful at bitmap resolution.
        yield vertices, closed
        return
    if len(lengths) % 2:
        lengths *= 2
    offset = pen.get("dashOffset", 0) * width % sum(lengths)
    index = 0
    while offset >= lengths[index]:
        offset -= lengths[index]
        index += 1
    remaining = lengths[index] - offset
    segment = []
    for start, end in zip(sequence, sequence[1:]):
        delta = end - start
        distance = abs(delta)
        walked = 0.0
        while walked < distance:
            step = min(remaining, distance - walked)
            if index % 2 == 0:
                if not segment:
                    segment.append(start + delta * (walked / distance))
                segment.append(start + delta * ((walked + step) / distance))
            walked += step
            remaining -= step
            if remaining < 1e-9:
                if segment:
                    yield segment, False
                    segment = []
                index = (index + 1) % len(lengths)
                remaining = lengths[index]
    if segment:
        yield segment, False


def _stroke(figures, pen, scale):
    width = pen["width"]
    if width < 0:
        return
    half = width / 2 if width else 0.5 / scale
    stroke_scale = min(scale, 4096 / max(1, half))
    def style(value):
        if isinstance(value, dict):
            return "triangle"
        return {1: "square", 2: "round", 3: "triangle", 17: "square", 18: "round",
                19: "triangle", 20: "triangle"}.get(value, "butt")

    start_cap, end_cap = style(pen.get("startCap", 0)), style(pen.get("endCap", 0))
    dash_cap = style(pen.get("dashCap", 0))
    join = {1: "bevel", 2: "round"}.get(pen.get("lineJoin", 0), "miter")
    limit = max(1, pen.get("miterLimit", 10))
    for vertices, closed in figures:
        for segment, ends in _dash_segments(vertices, closed, pen):
            start = start_cap if not closed and segment[0] == vertices[0] else dash_cap
            end = end_cap if not closed and segment[-1] == vertices[-1] else dash_cap
            yield from _stroke_outline(segment, ends, half, stroke_scale, start, join, limit, end)


def _over(data, index, color, cover=255):
    red, green, blue, alpha = color
    alpha = (alpha * cover + 127) // 255
    if not alpha:
        return
    dst_alpha = data[index + 3]
    if alpha == 255 or not dst_alpha:
        data[index:index + 4] = bytes((red, green, blue, alpha))
        return
    weight = dst_alpha * (255 - alpha)
    total = alpha * 255 + weight
    result = [(source * alpha * 255 + data[index + channel] * weight + total // 2) // total
              for channel, source in enumerate((red, green, blue))]
    data[index:index + 4] = bytes((*result, (total + 127) // 255))


def _wrap(value, mode):
    if mode == 4:
        return max(0, min(1, value))
    if mode:
        return 1 - abs(1 - value % 2)
    return value % 1


def _color_pair(a, b, amount, gamma=False):
    if gamma:
        rgb = [round(((x / 255) ** 2.2 * (1 - amount) + (y / 255) ** 2.2 * amount) ** (1 / 2.2) * 255)
               for x, y in zip(a[:3], b[:3])]
        return (*rgb, round(a[3] + (b[3] - a[3]) * amount))
    return tuple(round(x + (y - x) * amount) for x, y in zip(a, b))


def _stops(values, positions, t, gamma=False):
    i = bisect_right(positions, t)
    if i == 0:
        return values[0]
    if i == len(values):
        return values[-1]
    amount = (t - positions[i - 1]) / (positions[i] - positions[i - 1])
    if gamma is None:
        return values[i - 1] + (values[i] - values[i - 1]) * amount
    return _color_pair(values[i - 1], values[i], amount, gamma)


# Eight rows per tile, in GDI+ HatchStyle order, measured with opaque white
# foreground and black background. Diagonal tiles also have fractional cells.
_HATCH_ROWS = bytes.fromhex("""
ff00000000000000 0101010101010101 0102040810204080 8040201008040201
ff01010101010101 8142241818244281 0100000010000000 0100100001001000
1100440011004400 1144114411441144 5522558855225588 55aa558a55aa55a8
55aa55aa55aa55aa 77aaddaa77aaddaa eebbeebbeebbeebb eeffbbffeeffbbff
f7ff7ffff7ff7fff ffffffeffffffffe 1122448811224488 8844221188442211
3366cc993366cc99 cc663399cc663399 83070e1c3870e0c1 c1e070381c0e0783
1111111111111111 ff000000ff000000 aaaaaaaaaaaaaaaa ff00ff00ff00ff00
3333333333333333 ffff0000ffff0000 0000112244880000 0000884422110000
0f000000f0000000 0101010110101010 0110024008800420 8d0cc0d81b0330b1
8142241881422418 0018a4030018a403 8040201018244281 ff010101ff101010
112a44a21128448a 55aa55aa0f0f0f0f 0008100800018001 5500010001000100
0100440010004400 c021120c30408080 ff66ff99ff66ff99 ee91f1f1ee191f1f
ff111111ff111111 9966669999666699 0f0f0f0ff0f0f0f0 4122140814224180
081c3e7f3e1c0800
""")
_HATCH_DIAGONALS = {
    2: bytes.fromhex("82050a142850a041"),
    3: bytes.fromhex("41a05028140a0582"),
    5: bytes.fromhex("42a55a24245aa542"),
}


def brush_sampler(brush):
    kind = brush["type"]
    if kind == 0:
        return rgba(brush["color"])
    if kind == 1:
        foreground, background = rgba(brush["foreColor"]), rgba(brush["backColor"])
        style = brush["hatchStyle"]
        if not 0 <= style < len(_HATCH_ROWS) // 8:
            return background
        rows = _HATCH_ROWS[style * 8:style * 8 + 8]
        diagonal = _HATCH_DIAGONALS.get(style)
        bright = foreground if diagonal is None else _color_pair(background, foreground, 233 / 255)
        partial = _color_pair(background, foreground, 63 / 255) if diagonal else background

        def hatch(p):
            x, y = 1 << (math.floor(p.real) % 8), math.floor(p.imag) % 8
            if rows[y] & x:
                return bright
            return partial if diagonal and diagonal[y] & x else background

        return hatch
    if kind == 2:
        width, height, raw = brush["bitmap"]
        left, top, w, h = brush.get("dstRect", (0, 0, width, height))
        mode = brush["wrapMode"]

        def texture(p):
            x = min(width - 1, int(width * _wrap((p.real - left) / (w or 1), 4 if mode == 4 else mode & 1)))
            y = min(height - 1, int(height * _wrap((p.imag - top) / (h or 1), 4 if mode == 4 else mode & 2)))
            start = (y * width + x) * 4
            return raw[start:start + 4]

        return texture
    if kind == 4:
        if "point1" in brush:
            origin = complex(*brush["point1"])
            edge = complex(*brush["point2"]) - origin
        else:
            x, y, w, h = brush["rect"]
            if "angle" in brush:
                a, b, *_ = rotation(brush["angle"])
                edge = complex(a * w, b * h) if brush.get("isAngleScalable") else complex(a, b) * (abs(a * w) + abs(b * h))
                origin = complex(x + w / 2, y + h / 2) - edge / 2
            else:
                origin, edge = ((complex(x, y), complex(w, 0)), (complex(x, y), complex(0, h)),
                                (complex(x, y), complex(w, h)), (complex(x + w, y), complex(-w, h)))[brush["mode"] % 4]
        length = abs(edge) ** 2
        colors = rgba(brush["color1"]), rgba(brush["color2"])
        edge = edge.conjugate()
    else:
        polygon = tuple(complex(*p) for p in brush["points"])
        origin = complex(*brush["centerPoint"]) if "centerPoint" in brush else sum(polygon) / len(polygon)
        colors = rgba(brush.get("centerColor", 0xffffffff)), rgba(brush.get("surroundColors", (0xffffffff,))[0])
    gamma = brush.get("useGammaCorrection", False)
    interpolation = brush.get("interpolationColors")
    if interpolation:
        stops = tuple(map(rgba, interpolation[0]))
    blend = brush.get("blend")

    def sample(p):
        local = p - origin
        active_colors = colors
        if kind == 4:
            t = _wrap((local * edge).real / length if length else 0, brush["wrapMode"])
        else:
            t = 0
            if local:
                hit = math.inf
                surround = brush.get("surroundColors")
                for i, (a, b) in enumerate(zip(polygon, polygon[1:] + polygon[:1])):
                    edge_dir = b - a
                    det = (local.conjugate() * edge_dir).imag
                    if det:
                        along = ((a - origin).conjugate() * edge_dir).imag / det
                        u = (local.conjugate() * (origin - a)).imag / det
                        if 0 <= u <= 1 and 0 <= along < hit:
                            hit = along
                            if surround:
                                first = rgba(surround[min(i, len(surround) - 1)])
                                second = rgba(surround[min((i + 1) % len(polygon), len(surround) - 1)])
                                active_colors = colors[0], _color_pair(first, second, u, gamma)
                t = min(1, 1 / hit) if hit > 0 else 1
                focus = max(brush.get("focusScales", (0, 0)))
                if 0 <= focus < 1:
                    t = max(0, (t - focus) / (1 - focus))
        if interpolation:
            return _stops(stops, interpolation[1], t, gamma)
        if blend:
            t = _stops(blend[0], blend[1], t, None)
        shape = brush.get("blendTriangularShape") or brush.get("blendBellShape")
        if shape:
            peak, amount = shape
            t = (t / (peak or 1) if t < peak else (1 - t) / (1 - peak or 1))
            if "blendBellShape" in brush:
                t = (1 - math.cos(math.pi * t)) / 2
            t *= amount
        return _color_pair(*active_colors, max(0, min(1, t)), gamma)

    if (kind == 4 and type(brush) is dict and type(brush.get("wrapMode")) is int
            and "angle" not in brush and not gamma and not interpolation and not blend
            and not brush.get("blendTriangularShape") and not brush.get("blendBellShape")
            and 0 < length < math.inf
            and all(abs(value) <= 2.0**450 for value in (origin.real, origin.imag, edge.real, edge.imag))):
        if edge.imag == 0:
            sample.gradient_axis = 1
        elif edge.real == 0:
            sample.gradient_axis = 2
    return sample


_SOLID_MASK_PIXELS = 4 * 1024**2
_SOLID_BATCH_SPANS = 16 * 1024


def _bounded_solid_rows(rows):
    saved = []
    count = 0
    for row in rows:
        count += len(row[1])
        if count > _SOLID_BATCH_SPANS:
            return None, chain(saved, (row,), rows)
        saved.append(row)
    return saved, saved


def _solid_mask_fits(rect, clip, stride, web):
    left, top, right, bottom = clip
    x, y, width, height = rect
    width = min(right, math.ceil(x + width)) - max(left, math.floor(x))
    height = min(bottom, math.ceil(y + height)) - max(top, math.floor(y))
    count = width * height
    minimum = max(512, web.MIN_PIXELS) if web is not None else 512
    return (min(width, height) > 0 and minimum <= count <= _SOLID_MASK_PIXELS
            and (web is None or (height - 1) * stride + width * 4 + count <= web.MAX_BYTES))


def _paint_solid_path(data, stride, clip, smoothing, color, rows, web):
    left, top, right, bottom = clip
    red, green, blue, opacity = color
    x0, y0, x1, y1 = right, bottom, left, top
    area = 0
    runs = []
    alpha = bytes((opacity * amount + 127) // 255 for amount in range(256))
    for y, spans in rows:
        y += top
        if not top <= y < bottom:
            continue
        for lo, hi, cover in spans:
            effective = (opacity if cover >= 128 else 0) if smoothing in (0, 1, 3) else alpha[cover]
            lo, hi = max(left, left + lo), min(right, left + hi)
            if not effective or lo >= hi:
                continue
            x0, x1 = min(x0, lo), max(x1, hi)
            y0, y1 = min(y0, y), max(y1, y + 1)
            area += hi - lo
            runs.append((y, lo, hi, effective))
    if not runs:
        return True

    width, height = x1 - x0, y1 - y0
    count = width * height
    minimum = max(512, web.MIN_PIXELS) if web is not None else 512
    if area < minimum or area * 4 < count or count > _SOLID_MASK_PIXELS:
        return False
    if web is not None and (height - 1) * stride + width * 4 + count > web.MAX_BYTES:
        return False

    mask = bytearray(count)
    for y, lo, hi, amount in runs:
        offset = (y - y0) * width + lo - x0
        mask[offset:offset + hi - lo] = bytes((amount,)) * (hi - lo)
    # Give the glyph kernel the final alpha so it skips zero before blending.
    rgb = red << 16 | green << 8 | blue
    return layer_pixels_native.glyph_paint(data, stride, y0 * stride + x0 * 4, mask, width, 0,
                                          width, height, rgb, 255, 0, False, None)


def draw_paths(pixels, clip, transform, smoothing, appearance, commands):
    scale = max(0.01, min(2048, max(abs(complex(*transform[:2])), abs(complex(*transform[2:4])))))
    figures = paths(commands, scale)
    if not figures or not appearance:
        return EMPTY_RECT
    left, top, right, bottom = pixels.bounds(clip)
    data = pixels.writable_data()
    result = None
    for brush, pen, offset in appearance:
        matrix = _affine(transform, translation(*offset))
        source = _stroke(figures, pen, scale) if pen is not None else (p for p, _ in figures)
        contours = [[point(matrix, p) for p in path] for path in source]
        rect = bounds(p for path in contours for p in path)
        result = rect if result is None else union(result, rect)
        if left >= right or top >= bottom:
            continue
        fixed = []
        origin = complex(left, top)
        for contour in contours:
            values = [p - origin for p in contour]
            if len(values) >= 3:
                clipped = _clip_polygon([(_subpixel(p.real), _subpixel(p.imag)) for p in values],
                                        (right - left) * 256, (bottom - top) * 256)
                if len(clipped) >= 3:
                    fixed.append(clipped)
        if not fixed:
            continue
        sample = brush_sampler(brush)
        back = inverse(matrix)
        if callable(sample) and back is None:
            continue
        axis = getattr(sample, "gradient_axis", 0)
        if axis and (back[1] != 0 or back[2] != 0
                     or any(type(v) not in (int, float) or not abs(v) <= 2.0**450 for v in back)):
            axis = 0
        # Cache only a bounded number of samples and use the original sampler
        # at the first covered pixel. For a horizontal axis this color is
        # invariant across rows; for a vertical axis it is invariant across columns.
        colors = {} if axis == 1 and right - left <= 8192 and bottom - top >= 4 and rect[3] >= 3 else None
        # GDI+ uses alternate fill for the path, and nonzero fill for a stroke.
        rows = _coverage_spans(*fixed, even_odd=pen is None)
        if brush["type"] == 0 and 0 < sample[3] < 255 and (right - left) * (bottom - top) >= 512:
            web = layer_pixels_native._web_kernels()
            clip_box = left, top, right, bottom
            stride = pixels.width * 4
            if (_solid_mask_fits(rect, clip_box, stride, web)
                    and (web is not None or getattr(layer_pixels_native._native_library(), "glyph_paint", None) is not None)):
                try:
                    saved_rows, rows = _bounded_solid_rows(rows)
                except MemoryError:
                    rows = _coverage_spans(*fixed, even_odd=pen is None)
                else:
                    try:
                        if saved_rows is not None and _paint_solid_path(data, stride, clip_box, smoothing, sample,
                                                                       saved_rows, web):
                            continue
                    except MemoryError:
                        pass
        for y, spans in rows:
            if not 0 <= y < bottom - top:
                continue
            row = (top + y) * pixels.width
            center_y = top + y + 0.5
            row_color = None
            for lo, hi, cover in spans:
                if smoothing in (0, 1, 3):
                    cover = 255 if cover >= 128 else 0
                if not cover:
                    continue
                lo, hi = max(left, left + lo), min(right, left + hi)
                if lo >= hi:
                    continue
                if axis == 2 and row_color is None:
                    row_color = sample(point(back, complex(lo + 0.5, center_y)))
                solid = row_color if axis == 2 else sample
                if cover == 255 and not callable(solid) and solid[3] == 255:
                    data[(row + lo) * 4:(row + hi) * 4] = bytes(solid) * (hi - lo)
                    continue
                if colors is not None:
                    for x in range(lo, hi):
                        color = colors.get(x)
                        if color is None:
                            color = colors[x] = sample(point(back, complex(x + 0.5, center_y)))
                        _over(data, (row + x) * 4, color, cover)
                else:
                    for x in range(lo, hi):
                        color = solid(point(back, complex(x + 0.5, center_y))) if callable(solid) else solid
                        _over(data, (row + x) * 4, color, cover)
    return result or EMPTY_RECT


def _draw_bitmap_rgba(data, pitch, rows, columns, back, source, region):
    sw, sh, raw = source
    sx, sy, w, h = region
    a, b, c, d, tx, ty = back
    # Preserve the same operand order and built-in compensated summation
    # as the scalar sampler on the current Python runtime.
    last_x, last_y = sw - 1, sh - 1
    for j in rows:
        row = j * pitch
        center_y = j + 0.5
        cy, dy = c * center_y, d * center_y
        for i in columns:
            center_x = i + 0.5
            x, y = a * center_x + cy + tx, b * center_x + dy + ty
            if not (0 <= x < w and 0 <= y < h):
                continue
            source_x = x + sx
            if not 0 <= source_x < sw:
                continue
            source_y = y + sy
            if not 0 <= source_y < sh:
                continue
            u, v = source_x - 0.5, source_y - 0.5
            x0, y0 = math.floor(u), math.floor(v)
            fx, fy = u - x0, v - y0
            x1, y1 = min(last_x, x0 + 1), min(last_y, y0 + 1)
            x0, y0 = max(0, x0), max(0, y0)
            # Clipped centers guarantee floor starts at -1 or above and below the bitmap size.
            p0, p1 = (sw * y0 + x0) * 4, (sw * y0 + x1) * 4
            p2, p3 = (sw * y1 + x0) * 4, (sw * y1 + x1) * 4
            v0 = (1 - fx) * (1 - fy) * raw[p0 + 3]
            v1 = fx * (1 - fy) * raw[p1 + 3]
            v2 = (1 - fx) * fy * raw[p2 + 3]
            v3 = fx * fy * raw[p3 + 3]
            alpha = sum((v0, v1, v2, v3))
            if alpha and (opacity := round(alpha)):
                rgb = [round(sum((v0 * raw[p0 + ch], v1 * raw[p1 + ch], v2 * raw[p2 + ch],
                                  v3 * raw[p3 + ch])) / alpha) for ch in range(3)]
                _over(data, row + i * 4, (*rgb, opacity))


def draw_bitmap(pixels, clip, transform, source, region, *, mask=None, blit=None):
    left, top, right, bottom = pixels.bounds(clip)
    back = inverse(transform)
    sx, sy, w, h = region
    x, y, width, height = rect = bounds(point(transform, p) for p in rectangle((0, 0, w, h)))
    if back is None or w <= 0 or h <= 0:
        return rect
    sw, sh, raw = source
    data = pixels.writable_data()
    rows = range(max(top, math.floor(y)), min(bottom, math.ceil(y + height)))
    if not rows:
        return rect
    columns = range(max(left, math.floor(x)), min(right, math.ceil(x + width)))
    # At integer translations sample centers coincide, so the alpha blit has
    # the same pixels as the portable bilinear sampler and source-over blend.
    if (blit is not None and mask is None and len(rows) * len(columns) >= 64
            and transform[:4] == IDENTITY[:4] and 0 <= sx <= sw - w and 0 <= sy <= sh - h
            and all(float(value).is_integer() for value in (x, y, sx, sy, w, h))
            and len(data) == pixels.width * pixels.height * 4 and type(raw) is bytes and len(raw) == sw * sh * 4):
        blit(data, pixels.width, pixels.height, raw, sw, sh, tuple(map(int, region)), (int(x), int(y), int(w), int(h)),
             blend="alpha", clip=clip)
        return rect
    if (mask is None and type(raw) is bytes and type(sw) is int and type(sh) is int
            and min(sw, sh) > 0 and len(raw) == sw * sh * 4
            and all(type(value) in (int, float) for value in (*back, *region))):
        area = (columns.start, rows.start, columns.stop, rows.stop)
        if not layer_pixels_native.draw_bitmap_rgba(data, raw, (pixels.width, pixels.height), (sw, sh),
                                                   area, back, region):
            _draw_bitmap_rgba(data, pixels.width * 4, rows, columns, back, source, region)
        return rect
    for j in rows:
        row = j * pixels.width * 4
        for i in columns:
            p = point(back, complex(i + 0.5, j + 0.5))
            if not (0 <= p.real < w and 0 <= p.imag < h and
                    0 <= p.real + sx < sw and 0 <= p.imag + sy < sh):
                continue
            if mask is not None:
                opacity = raw[int(p.imag + sy) * sw + int(p.real + sx)]
                if opacity:
                    _over(data, row + i * 4, mask(i, j), opacity)
                continue
            u, v = p.real + sx - 0.5, p.imag + sy - 0.5
            a, b = math.floor(u), math.floor(v)
            fx, fy = u - a, v - b
            weights = ((1 - fx) * (1 - fy), fx * (1 - fy), (1 - fx) * fy, fx * fy)
            values = []
            for py in (b, b + 1):
                for px in (a, a + 1):
                    start = 4 * (sw * min(sh - 1, max(0, py)) + min(sw - 1, max(0, px)))
                    values.append(raw[start:start + 4])
            alpha = sum(weight * value[3] for weight, value in zip(weights, values))
            if alpha:
                rgb = [round(sum(weight * value[3] * value[c] for weight, value in zip(weights, values)) / alpha)
                       for c in range(3)]
                _over(data, row + i * 4, (*rgb, round(alpha)))
    return rect
