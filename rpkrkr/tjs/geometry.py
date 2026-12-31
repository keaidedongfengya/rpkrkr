"""Portable TJS Rect, using krkrz's half-open edge coordinates."""

from .interp import NativeClass, NativeFunction, TjsObject, TjsRuntimeError, NULL, to_int


_EDGES = ("left", "top", "right", "bottom")


def layer_clip(layer, origin):
    """Intersect a layer's display rectangle with its ancestors in window coordinates."""
    x, y = origin
    left, top = x, y
    right = x + to_int(layer.get("width"))
    bottom = y + to_int(layer.get("height"))
    seen = {id(layer)}
    parent = layer.get("parent")
    while isinstance(parent, TjsObject) and parent is not NULL and id(parent) not in seen:
        x -= to_int(layer.get("left"))
        y -= to_int(layer.get("top"))
        left, top = max(left, x), max(top, y)
        right = min(right, x + to_int(parent.get("width")))
        bottom = min(bottom, y + to_int(parent.get("height")))
        seen.add(id(parent))
        layer, parent = parent, parent.get("parent")
    return left, top, right, bottom


def _edges(rect):
    return tuple(rect.get(name) for name in _EDGES)


def _empty(edges):
    left, top, right, bottom = edges
    return left >= right or top >= bottom


def _write(rect, edges):
    for name, value in zip(_EDGES, edges):
        rect.set(name, to_int(value))


def make_rect_class(interp):
    cls = NativeClass("Rect")
    cls.fields.update(dict.fromkeys(_EDGES, 0))

    def require_rect(value):
        if (not isinstance(value, TjsObject) or value.invalid
                or not interp.binop("T_INSTANCEOF", value, cls)):
            raise TjsRuntimeError("Expected a Rect")
        return _edges(value)

    def ctor(this, args):
        if len(args) == 1:
            _write(this, require_rect(args[0]))
        elif len(args) == 4:
            _write(this, args)

    def set_size(this, args):
        left, top, _, _ = _edges(this)
        _write(this, (left, top, left + to_int(args[0]), top + to_int(args[1])))

    def set_rect(this, args):
        left, top, right, bottom = args[:4]
        _write(this, (left, top, right, bottom))

    def set_offset(this, args):
        left, top, right, bottom = _edges(this)
        x, y = map(to_int, args[:2])
        _write(this, (x, y, right - left + x, bottom - top + y))

    def add_offset(this, args):
        left, top, right, bottom = _edges(this)
        x, y = map(to_int, args[:2])
        _write(this, (left + x, top + y, right + x, bottom + y))

    def combine(this, args, *, union=False, update=False):
        if args[0] is NULL:
            return None
        left, top, right, bottom = _edges(this)
        x1, y1, x2, y2 = require_rect(args[0])
        if union:
            edges = (min(left, x1), min(top, y1), max(right, x2), max(bottom, y2))
        else:
            edges = (max(left, x1), max(top, y1), min(right, x2), min(bottom, y2))
        if _empty(edges):
            return 0
        if update:
            _write(this, edges)
        return 1

    def included(this, args):
        if args[0] is NULL:
            return None
        own, other = _edges(this), require_rect(args[0])
        return int(not (_empty(own) or _empty(other)) and
                   other[0] <= own[0] <= own[2] <= other[2] and
                   other[1] <= own[1] <= own[3] <= other[3])

    def included_pos(this, args):
        left, top, right, bottom = _edges(this)
        x, y = map(to_int, args[:2])
        return int(left <= x < right and top <= y < bottom)

    methods = {
        "Rect": ctor, "setSize": set_size, "setOffset": set_offset, "addOffset": add_offset,
        "finalize": lambda t, a: None,
        "set": set_rect, "clear": lambda t, a: _write(t, (0, 0, 0, 0)),
        "isEmpty": lambda t, a: int(_empty(_edges(t))),
        "clip": lambda t, a: combine(t, a, update=True),
        "union": lambda t, a: combine(t, a, union=True, update=True),
        "intersects": combine, "included": included, "includedPos": included_pos,
        "equal": lambda t, a: None if a[0] is NULL else int(_edges(t) == require_rect(a[0])),
    }
    cls.methods.update((name, NativeFunction(name, fn)) for name, fn in methods.items())
    for edge in _EDGES:
        cls.properties[edge] = (
            NativeFunction("(getter)", lambda t, a, e=edge: t.get(e)),
            NativeFunction("(setter)", lambda t, a, e=edge: t.set(e, to_int(a[0]))),
        )
    for name, start, end in (("width", "left", "right"), ("height", "top", "bottom")):
        cls.properties[name] = (
            NativeFunction("(getter)", lambda t, a, s=start, e=end: t.get(e) - t.get(s)),
            NativeFunction("(setter)", lambda t, a, s=start, e=end: t.set(e, t.get(s) + to_int(a[0]))),
        )
    cls.properties["nativeArray"] = (
        NativeFunction("getNativeArray", lambda t, a: id(t) & 0xffffffff), None,
    )
    return cls
