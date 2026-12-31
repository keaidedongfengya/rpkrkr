"""Find the center of the transformed vertices in an AGG SVG drawing."""

import math
import re


_NUMBER = r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?"
_NUMBERS = re.compile(_NUMBER)
_PATH = re.compile(_NUMBER + r"|[a-zA-Z]")
_COMMAND_SIZE = dict(M=2, L=2, H=1, V=1, C=6, S=4, Q=4, T=2, A=7)
_TRANSFORMS = re.compile(r"([a-zA-Z]+)\s*\(([^)]*)\)")
_IDENTITY = (1, 0, 0, 1, 0, 0)


def _numbers(text):
    return list(map(float, _NUMBERS.findall(text)))


def _number(text):
    match = _NUMBERS.match(text.lstrip())
    return float(match[0]) if match else 0.0


def _affine(first, second):
    a, b, c, d, x, y = first
    e, f, g, h, u, v = second
    return (a * e + c * f, b * e + d * f, a * g + c * h, b * g + d * h,
            a * u + c * v + x, b * u + d * v + y)


def _transforms(text, result):
    for command, params in _TRANSFORMS.findall(text):
        values = _numbers(params)
        if not all(map(math.isfinite, values)):
            continue
        if command == "matrix" and len(values) == 6:
            transform = tuple(values)
        elif command in ("translate", "scale") and len(values) in (1, 2):
            x = values[0]
            if command == "translate":
                transform = (1, 0, 0, 1, x, values[1] if len(values) == 2 else 0)
            else:
                transform = (x, 0, 0, values[-1], 0, 0)
        elif command == "rotate" and len(values) in (1, 3):
            angle = math.radians(values[0])
            c, s = math.cos(angle), math.sin(angle)
            x, y = values[1:] if len(values) == 3 else (0, 0)
            transform = (c, s, -s, c, x - c * x + s * y, y - s * x - c * y)
        elif command in ("skewX", "skewY") and len(values) == 1:
            skew = math.tan(math.radians(values[0]))
            transform = (1, 0, skew, 1, 0, 0) if command == "skewX" else (1, skew, 0, 1, 0, 0)
        else:
            continue
        result = _affine(result, transform)
    return result


def _arc_vertices(start, end, rx, ry, rotation, large, sweep):
    if not rx or not ry or start == end:
        return
    rx, ry = abs(rx), abs(ry)
    rot = complex(math.cos(math.radians(rotation)), math.sin(math.radians(rotation)))
    delta = (start - end) / (2 * rot)
    unit = complex(delta.real / rx, delta.imag / ry)
    length = abs(unit)
    if not length or not math.isfinite(length):
        return
    if length > 1:
        rx *= length
        ry *= length
        unit /= length
        length = 1
    sign = 1 if bool(large) != bool(sweep) else -1
    offset = -1j * sign * unit * math.sqrt(max(0, 1 / length ** 2 - 1))
    center = (start + end) / 2 + rot * complex(offset.real * rx, offset.imag * ry)
    initial = unit - offset
    target = -unit - offset
    angle = math.atan2(initial.imag, initial.real)
    turn = math.atan2(target.imag, target.real) - angle
    turn = turn % math.tau if sweep else -(-turn % math.tau)
    segments = max(1, math.ceil(abs(turn) / (math.pi / 2)))
    step = turn / segments
    tangent = 4 / 3 * math.tan(step / 4)

    def point(value):
        return center + rot * complex(value.real * rx, value.imag * ry)

    for n in range(segments):
        a, b = angle + n * step, angle + (n + 1) * step
        first = complex(math.cos(a), math.sin(a))
        last = complex(math.cos(b), math.sin(b))
        yield point(first * (1 + 1j * tangent))
        yield point(last * (1 - 1j * tangent))
        yield point(last)


def _path_segments(data):
    args = _PATH.findall(data)
    current = start = control = 0j
    previous = command = ""
    index = 0
    while index < len(args):
        if args[index].isalpha():
            command = args[index]
            index += 1
        kind = command.upper()
        if kind == "Z":
            yield kind, (current, start)
            current, previous, command = start, kind, ""
            continue
        size = _COMMAND_SIZE.get(kind)
        if size is None or index + size > len(args):
            break
        try:
            values = tuple(map(float, args[index:index + size]))
        except ValueError:
            break
        if not all(map(math.isfinite, values)):
            break
        index += size
        relative = current if command.islower() else 0j
        origin = current
        if kind == "H":
            current = complex(relative.real + values[0], current.imag)
            points = [current]
        elif kind == "V":
            current = complex(current.real, relative.imag + values[0])
            points = [current]
        elif kind == "A":
            target = relative + complex(*values[-2:])
            points = [*_arc_vertices(current, target, *values[:5]), target]
            current = target
        else:
            points = [relative + complex(x, y) for x, y in zip(values[::2], values[1::2])]
            if kind in ("S", "T"):
                smooth = ("C", "S") if kind == "S" else ("Q", "T")
                points.insert(0, 2 * current - control if previous in smooth else current)
            if len(points) > 1:
                control = points[-2]
            current = points[-1]
        if kind == "M":
            start = current
        yield kind, (origin, *points)
        previous = kind


def _path_vertices(data):
    for kind, vertices in _path_segments(data):
        if kind != "Z":
            yield from vertices[1:]


def _shape_vertices(node):
    def value(name):
        return _number(node.get(name, ""))

    if node.tag == "path":
        yield from _path_vertices(node.get("d", ""))
    elif node.tag == "line":
        yield complex(value("x1"), value("y1"))
        yield complex(value("x2"), value("y2"))
    elif node.tag in ("polygon", "polyline"):
        points = _numbers(node.get("points", ""))
        yield from (complex(x, y) for x, y in zip(points[::2], points[1::2]))
    elif node.tag == "rect":
        x, y, w, h = (value(key) for key in ("x", "y", "width", "height"))
        if w > 0 and h > 0:
            yield from (complex(horiz, vert) for horiz in (x, x + w) for vert in (y, y + h))
    elif node.tag in ("circle", "ellipse"):
        x, y = value("cx"), value("cy")
        rx, ry = (value("r"), value("r")) if node.tag == "circle" else (value("rx"), value("ry"))
        if rx > 0 and ry > 0:
            # Ellipses are symmetric. Opposite control vertices keep the
            # center invariant under skew and rotation.
            k = 4 / 3 * math.tan(math.pi / 8)
            for sx in (-1, 1):
                for sy in (-1, 1):
                    yield complex(x + rx * sx, y + ry * k * sy)
                    yield complex(x + rx * k * sx, y + ry * sy)


def svg_center(root):
    def vertices(node, inherited):
        if node.tag in ("defs", "clipPath", "mask", "pattern", "symbol"):
            return
        matrix = _transforms(node.get("transform", ""), inherited)
        a, b, c, d, u, v = matrix
        for point in _shape_vertices(node):
            yield a * point.real + c * point.imag + u, b * point.real + d * point.imag + v
        for child in node:
            yield from vertices(child, matrix)

    left = top = math.inf
    right = bottom = -math.inf
    for x, y in vertices(root, _IDENTITY):
        if math.isfinite(x) and math.isfinite(y):
            left, right = min(left, x), max(right, x)
            top, bottom = min(top, y), max(bottom, y)
    return ((left + right) / 2, (top + bottom) / 2) if left <= right else (0.0, 0.0)
