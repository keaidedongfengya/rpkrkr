"""The TJS interface of wamsoft's layerExDraw plugin."""

from base64 import b64decode, b64encode
from collections import deque
from dataclasses import dataclass
import json
import math
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
from weakref import WeakSet

from . import PythonPlugin
from .tjs import (
    NULL, NativeClass, NativeFunction, TjsArray, TjsObject, TjsRuntimeError, to_bool, to_int, to_num, to_str,
)
from ..tjs.layer_pixels import LayerPixels
from .agg_svg_geometry import _affine
from . import layer_draw_raster as raster
from .layer_draw_encoders import write_image


class GdiError(RuntimeError):
    pass
from .legacy_font import _font_faces
from .legacy_layer import _layer_pixels
from .legacy_parsers import read_storage, require


_ID = raster.IDENTITY
_EMPTY = raster.EMPTY_RECT
_RECORD_HEADER = b"RPKR-layerExDraw/1\n"
_RECT = ("x", "y", "width", "height")
_MATRIX = ("m11", "m12", "m21", "m22", "dx", "dy")
_SHAPES = {
    "drawArc": 6, "drawPie": 6, "drawBezier": 8, "drawBeziers": 1,
    "drawClosedCurve": 1, "drawClosedCurve2": 2, "drawCurve": 1, "drawCurve2": 2,
    "drawCurve3": 4, "drawEllipse": 4, "drawLine": 4, "drawLines": 1,
    "drawPolygon": 1, "drawRectangle": 4, "drawRectangles": 1,
}
_POINT_SEQUENCES = frozenset(("drawBeziers", "drawClosedCurve", "drawClosedCurve2", "drawCurve",
                              "drawCurve2", "drawCurve3", "drawLines", "drawPolygon", "drawRectangles"))


def _enums():
    groups = (
        ("", 0, "Ok GenericError InvalidParameter OutOfMemory ObjectBusy InsufficientBuffer NotImplemented "
         "Win32Error WrongState Aborted FileNotFound ValueOverflow AccessDenied UnknownImageFormat "
         "FontFamilyNotFound FontStyleNotFound NotTrueTypeFont UnsupportedGdiplusVersion "
         "GdiplusNotInitialized PropertyNotFound PropertyNotSupported"),
        ("FontStyle", 0, "Regular Bold Italic BoldItalic"),
        ("BrushType", 0, "SolidColor HatchFill TextureFill PathGradient LinearGradient"),
        ("DashStyle", 0, "Solid Dash Dot DashDot DashDotDot"),
        ("HatchStyle", 0, "Horizontal Vertical ForwardDiagonal BackwardDiagonal Cross DiagonalCross "
         "05Percent 10Percent 20Percent 25Percent 30Percent 40Percent 50Percent 60Percent 70Percent "
         "75Percent 80Percent 90Percent LightDownwardDiagonal LightUpwardDiagonal DarkDownwardDiagonal "
         "DarkUpwardDiagonal WideDownwardDiagonal WideUpwardDiagonal LightVertical LightHorizontal "
         "NarrowVertical NarrowHorizontal DarkVertical DarkHorizontal DashedDownwardDiagonal "
         "DashedUpwardDiagonal DashedHorizontal DashedVertical SmallConfetti LargeConfetti ZigZag Wave "
         "DiagonalBrick HorizontalBrick Weave Plaid Divot DottedGrid DottedDiamond Shingle Trellis Sphere "
         "SmallGrid SmallCheckerBoard LargeCheckerBoard OutlinedDiamond SolidDiamond Total"),
        ("LinearGradientMode", 0, "Horizontal Vertical ForwardDiagonal BackwardDiagonal"),
        ("LineCap", 0, "Flat Square Round Triangle"),
        ("LineCap", 16, "NoAnchor SquareAnchor RoundAnchor DiamondAnchor ArrowAnchor"),
        ("LineJoin", 0, "Miter Bevel Round MiterClipped"),
        ("PenAlignment", 0, "Center Inset"),
        ("WrapMode", 0, "Tile TileFlipX TileFlipY TileFlipXY Clamp"),
        ("MatrixOrder", 0, "Prepend Append"),
        ("ImageType", 0, "Unknown Bitmap Metafile"),
        ("SmoothingMode", -1, "Invalid Default HighSpeed HighQuality None AntiAlias"),
        ("TextRenderingHint", 0, "SystemDefault SingleBitPerPixelGridFit SingleBitPerPixel "
         "AntiAliasGridFit AntiAlias ClearTypeGridFit"),
    )
    constants = {prefix + name: value for prefix, first, names in groups
                 for value, name in enumerate(names.split(), first)}
    for flip, mask in (("None", 0), ("X", 4), ("Y", 6), ("XY", 2)):
        for rotation, suffix in enumerate(("None", "90", "180", "270")):
            constants["Rotate" + suffix + "Flip" + flip] = (rotation + (mask & 2)) % 4 + (mask & 4)
    return constants | dict(FontStyleUnderline=4, FontStyleStrikeout=8,
                            DashCapFlat=0, DashCapRound=2, DashCapTriangle=3,
                            HatchStyleLargeGrid=4, HatchStyleMin=0, HatchStyleMax=52)


_ENCODERS = (
    "CompressionLZW CompressionCCITT3 CompressionCCITT4 CompressionRle CompressionNone "
    "ScanMethodInterlaced ScanMethodNonInterlaced VersionGif87 VersionGif89 RenderProgressive "
    "RenderNonProgressive TransformRotate90 TransformRotate180 TransformRotate270 "
    "TransformFlipHorizontal TransformFlipVertical"
).split()


def _real(value):
    value = to_num(value)
    if not math.isfinite(value) or abs(value) > 3.4028234663852886e38:
        raise TjsRuntimeError("Invalid GDI+ real value")
    return struct.unpack("<f", struct.pack("<f", value))[0]


def _arg(args, i, default=None):
    return args[i] if i < len(args) and args[i] is not None else default


def _array(value):
    return value.items if isinstance(value, TjsArray) and not value.invalid else ()


def _object(value):
    return isinstance(value, TjsObject) and value is not NULL and not value.invalid


def _fields(interp, obj, fields):
    values = _array(obj)
    if isinstance(obj, TjsArray):
        return tuple(_real(_arg(values, i, 0)) for i in range(len(fields)))
    return tuple(_real(interp.get_member(obj, key, missing=0)) for key in fields) if _object(obj) else (0.0,) * len(fields)


def _data(this, kind):
    value = this.get("_layer_draw_" + kind) if _object(this) else None
    if value is None:
        raise TjsRuntimeError("GdiPlus.%s required" % kind)
    return value


def _method(cls, name, callback, count=0):
    def invoke(this, args):
        require(args, count, cls.name + "." + name)
        return callback(this, args)

    cls.methods[name] = NativeFunction(name, invoke)


def _property(cls, name, getter, setter=None):
    cls.properties[name] = (NativeFunction("(getter)", lambda this, args: getter(this)),
                            NativeFunction("(setter)", lambda this, args: setter(this, args[0])) if setter else None)


def _value_object(cls, key, value):
    obj = TjsObject(cls=cls)
    obj.class_names = [cls.name]
    obj.set("_layer_draw_" + key, value)
    return obj


def _geometry_classes(interp, host, objects):
    point = NativeClass("PointF", strict_member_reads=True)
    rect = NativeClass("RectF", strict_member_reads=True)
    matrix = NativeClass("Matrix", strict_member_reads=True)
    point_fields = ("x", "y")

    for cls, keys in ((point, point_fields), (rect, _RECT)):
        name = cls.name

        def create(this, args, key=name, size=len(keys)):
            this.set("_layer_draw_" + key, list(map(_real, args[:size])))
            objects.add(this)

        _method(cls, name, create, len(keys))
        for i, field in enumerate(keys):
            _property(cls, field, lambda this, k=name, j=i: _data(this, k)[j],
                      lambda this, value, k=name, j=i: _data(this, k).__setitem__(j, _real(value)))
        _method(cls, "Equals", lambda this, args, k=name, f=keys:
                int(tuple(_data(this, k)) == _fields(interp, args[0], f)), 1)

    def rect_obj(values):
        value = _value_object(rect, "RectF", list(map(_real, values)))
        objects.add(value)
        return value

    def location(values):
        value = _value_object(point, "PointF", list(values[:2]))
        objects.add(value)
        return value

    for name, getter in {
        "left": lambda r: r[0], "top": lambda r: r[1],
        "right": lambda r: _real(r[0] + r[2]), "bottom": lambda r: _real(r[1] + r[3]),
        "location": location,
        "bounds": rect_obj,
    }.items():
        _property(rect, name, lambda this, get=getter: get(_data(this, "RectF")))

    def inflate(this, dx, dy):
        x, y, w, h = _data(this, "RectF")
        this.set("_layer_draw_RectF", list(map(_real, (x - dx, y - dy, w + 2 * dx, h + 2 * dy))))

    def offset(this, args):
        values = _data(this, "RectF")
        values[:2] = [_real(a + _real(b)) for a, b in zip(values, args[:2])]

    def intersects(this, args):
        x, y, w, h = _data(this, "RectF")
        a, b, c, d = _fields(interp, args[0], _RECT)
        left, top = int(max(x, a)), int(max(y, b))
        right, bottom = int(min(x + w, a + c)), int(min(y + h, b + d))
        return int(left < right and top < bottom)

    def union(this, args):
        current = _data(this, "RectF")
        other = _fields(interp, args[0], _RECT)
        left, top = int(min(current[0], other[0])), int(min(current[1], other[1]))
        right = int(max(current[0] + current[2], other[0] + other[2]))
        bottom = int(max(current[1] + current[3], other[1] + other[3]))
        result = list(map(_real, (left, top, right - left, bottom - top)))
        this.set("_layer_draw_RectF", result)
        return int(result[2] > 0 and result[3] > 0)

    _method(rect, "Clone", lambda this, args: rect_obj(_data(this, "RectF")))
    _method(rect, "Inflate", lambda this, args: inflate(this, *map(_real, args[:2])), 2)
    _method(rect, "InflatePoint", lambda this, args: inflate(this, *_fields(interp, args[0], point_fields)), 1)
    _method(rect, "IntersectsWith", intersects, 1)
    _method(rect, "IsEmptyArea", lambda this, args: int(min(_data(this, "RectF")[2:]) <= 0))
    _method(rect, "Offset", offset, 2)
    _method(rect, "Union", union, 1)

    def matrix_value(obj):
        return tuple(_data(obj, "Matrix")) if _object(obj) and obj.get("_layer_draw_Matrix") is not None else _fields(interp, obj, _MATRIX)

    def set_matrix(this, value):
        this.set("_layer_draw_Matrix", tuple(map(_real, value)))
        return 0

    def create_matrix(this, args):
        if len(args) not in (0, 2, 6):
            raise TjsRuntimeError("Invalid GdiPlus.Matrix constructor arguments")
        if len(args) == 2:
            x, y, width, height = _fields(interp, args[0], _RECT)
            points = _array(args[1])
            if len(points) != 3 or not width or not height:
                value = _ID
            else:
                first, second, third = (_fields(interp, item, ("x", "y")) for item in points)
                m11 = (second[0] - first[0]) / width
                m12 = (second[1] - first[1]) / width
                m21 = (third[0] - first[0]) / height
                m22 = (third[1] - first[1]) / height
                value = (m11, m12, m21, m22,
                         first[0] - m11 * x - m21 * y,
                         first[1] - m12 * x - m22 * y)
        else:
            value = _ID if not args else tuple(map(_real, args))
        this.set("_layer_draw_Matrix", value)
        this.set("_layer_draw_status", 0)
        objects.add(this)

    def change_matrix(this, op, args, size):
        order = to_int(_arg(args, size, 0))
        before = _data(this, "Matrix")
        value = op(args)
        return set_matrix(this, _affine(value, before) if order else _affine(before, value))

    def invert(this, args):
        inv = raster.inverse(_data(this, "Matrix"))
        if inv is None:
            this.set("_layer_draw_status", 2)
            return 2
        return set_matrix(this, inv)

    def last_status(this, args):
        value = this.get("_layer_draw_status") or 0
        this.set("_layer_draw_status", 0)
        return value

    def rotate_at(args):
        x, y = _fields(interp, args[1], point_fields)
        cosine, sine, minus_sine, _, _, _ = raster.rotation(_real(args[0]))
        return (cosine, sine, minus_sine, cosine,
                x * (1.0 - cosine) + y * sine, -x * sine + y * (1.0 - cosine))

    _method(matrix, "Matrix", create_matrix)
    _method(matrix, "OffsetX", lambda this, args: _data(this, "Matrix")[4])
    _method(matrix, "OffsetY", lambda this, args: _data(this, "Matrix")[5])
    _method(matrix, "SetElements", lambda this, args: set_matrix(this, args[:6]), 6)
    _method(matrix, "Reset", lambda this, args: set_matrix(this, _ID))
    _method(matrix, "Equals", lambda this, args: int(_data(this, "Matrix") == matrix_value(args[0])), 1)
    _method(matrix, "IsIdentity", lambda this, args: int(_data(this, "Matrix") == _ID))
    _method(matrix, "IsInvertible", lambda this, args: int(raster.inverse(_data(this, "Matrix")) is not None))
    _method(matrix, "Invert", invert)
    _method(matrix, "GetLastStatus", last_status)
    changes = {
        "Multiply": (1, lambda args: matrix_value(args[0])),
        "Rotate": (1, lambda args: raster.rotation(_real(args[0]))),
        "RotateAt": (2, rotate_at),
        "Scale": (2, lambda args: (_real(args[0]), 0, 0, _real(args[1]), 0, 0)),
        "Shear": (2, lambda args: (1, _real(args[1]), _real(args[0]), 1, 0, 0)),
        "Translate": (2, lambda args: raster.translation(*map(_real, args[:2]))),
    }
    for name, (n, op) in changes.items():
        _method(matrix, name, lambda this, args, f=op, size=n: change_matrix(this, f, args, size), n)
    host.static_methods.update(PointF=point, RectF=rect, Matrix=matrix)
    return rect_obj, matrix_value


@dataclass
class _DrawState:
    transform: tuple = _ID
    view: tuple = _ID
    update: int = 1
    smoothing: int = 4
    hint: int = 4
    record: list | None = None


def _json_encode(obj):
    if isinstance(obj, bytes):
        return {"$rgba": b64encode(obj).decode("ascii")}
    raise TypeError("Unsupported drawing record value")


def _json_decode(obj):
    if set(obj) == {"$rgba"}:
        return b64decode(obj["$rgba"], validate=True)
    return obj


def _snapshot(pixels):
    return pixels.width, pixels.height, bytes(pixels.data)


def install(context):
    interp, storage = context.tjs, context.storage
    host = NativeClass("GdiPlus", strict_member_reads=True)
    host.static_methods.update(_enums())
    objects = WeakSet()
    rect_obj, matrix_value = _geometry_classes(interp, host, objects)
    layers = WeakSet()
    private_faces = {}
    font_collection = None
    font_buffers = []
    windows = None
    if storage is not None and storage.supports_windows_host():
        from .layer_draw_windows import gdi_plus

        windows = gdi_plus()

    windows_open = windows is not None

    def release_windows():
        nonlocal font_collection, windows_open
        if not windows_open:
            return
        if font_collection is not None:
            windows.release_fonts(font_collection)
            font_collection = None
            font_buffers.clear()
        windows.shutdown()
        windows_open = False

    if windows_open:
        context.defer(release_windows)

    def collection_for(family):
        return font_collection if family.casefold() in private_faces else None

    def state_for(layer):
        state = layer.get("_layer_draw_state")
        if state is None:
            state = _DrawState()
            layer.set("_layer_draw_state", state)
            layers.add(layer)
        return state

    def update(layer, pixels, args=(), enabled=True):
        context.layer_mark_modified(layer, pixels)
        if enabled:
            interp.call_function(interp.get_member(layer, "update"), layer, list(args))

    def get_shape(name, args):
        require(args, _SHAPES[name], name)
        if name in _POINT_SEQUENCES:
            fields = _RECT if name == "drawRectangles" else ("x", "y")
            items = tuple(_fields(interp, obj, fields) for obj in _array(args[0]))
            if name == "drawCurve3":
                return name, (items, to_int(args[1]), to_int(args[2]), _real(args[3]))
            return name, (items, *map(_real, args[1:_SHAPES[name]]))
        return name, tuple(map(_real, args[:_SHAPES[name]]))

    def native_type(name, constructor, count=0):
        cls = NativeClass(name, strict_member_reads=True)

        def create(this, args):
            constructor(this, args)
            objects.add(this)

        _method(cls, name, create, count)
        host.static_methods[name] = cls
        return cls

    path = native_type("Path", lambda this, args: this.set("_layer_draw_Path", []))
    for name in _SHAPES:
        _method(path, name, lambda this, args, n=name: _data(this, "Path").append(get_shape(n, args)))
    for name in ("startFigure", "closeFigure"):
        _method(path, name, lambda this, args, n=name: _data(this, "Path").append((n, ())))

    def load_image(name):
        if windows is not None and name.casefold().endswith((".bmp", ".gif", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".emf", ".wmf", ".ico")):
            try:
                with TemporaryDirectory(prefix="rpkrkr-draw-") as temp:
                    location = Path(temp) / "image"
                    with storage.storage_open(storage.find_storage(name) or name) as source, location.open("wb") as target:
                        while chunk := source.read(256 * 1024):
                            target.write(chunk)
                    info = windows.inspect_file(str(location))
                    if info["type"] == 2:
                        return info | dict(metafile=location.read_bytes(), bitmap=None, status=0)
            except (OSError, ValueError, GdiError, TjsRuntimeError) as error:
                if name.casefold().endswith((".emf", ".wmf")):
                    raise TjsRuntimeError("cannot open:" + name) from error
                info = {}
        else:
            info = {}
        path = context.resolve_bitmap(name)
        if path is None:
            raise TjsRuntimeError("cannot open:" + name)
        try:
            pixels, _ = context.read_bitmap(path)
        except (ValueError, OSError, KeyError, TjsRuntimeError) as error:
            raise TjsRuntimeError("cannot open:" + name) from error
        return info | dict(bitmap=_snapshot(pixels), status=0, type=1)

    def metafile_info(raw):
        with TemporaryDirectory(prefix="rpkrkr-draw-") as temp:
            source = Path(temp) / "source.emf"
            source.write_bytes(raw)
            info = windows.inspect_file(str(source))
        if info["type"] != 2:
            raise ValueError("Expected a GDI+ metafile")
        return info | dict(metafile=raw, bitmap=None, status=0)

    def image_input(value):
        if isinstance(value, str):
            info = load_image(value)
            return image_pixels(info)
        if _object(value):
            image = value.get("_layer_draw_Image")
            if image is not None:
                return image_pixels(image)
            if "Layer" in interp.class_instance_names(value):
                return _snapshot(_layer_pixels(context, value))

    def image_pixels(info):
        if info["bitmap"] is not None:
            return info["bitmap"]
        if windows is not None and info.get("metafile"):
            x, y, w, h = info["bounds"]
            left, top, right, bottom = math.floor(x), math.floor(y), math.ceil(x + w), math.ceil(y + h)
            pixels = LayerPixels(max(1, right - left), max(1, bottom - top))
            render_metafile(pixels, None, raster.translation(-left, -top), info["metafile"])
            return _snapshot(pixels)

    def image_descriptor(value):
        if isinstance(value, str):
            info = load_image(value)
        elif _object(value) and value.get("_layer_draw_Image") is not None:
            info = value.get("_layer_draw_Image")
        elif _object(value) and "Layer" in interp.class_instance_names(value):
            bitmap = _snapshot(_layer_pixels(context, value))
            return bitmap, (0.0, 0.0, float(bitmap[0]), float(bitmap[1]))
        else:
            return None, _EMPTY
        return image_pixels(info), info.get("bounds", (0, 0, *info.get("width_height",
                                         (info["bitmap"][0], info["bitmap"][1]) if info["bitmap"] else (0, 0))))

    def make_image(info):
        obj = _value_object(image, "Image", info)
        objects.add(obj)
        return obj

    def new_image(this, args):
        if args and not isinstance(args[0], str):
            raise TjsRuntimeError("Invalid GdiPlus.Image constructor arguments")
        this.set("_layer_draw_Image", load_image(args[0]) if args else dict(bitmap=None, status=0, type=0))

    image = native_type("Image", new_image)

    def image_size(this, axis):
        info = _data(this, "Image")
        return info.get(("width", "height")[axis], info["bitmap"][axis] if info["bitmap"] is not None else 0)

    def rotate_flip(this, args):
        info = _data(this, "Image")
        value = to_int(args[0])
        if info["bitmap"] is None or not 0 <= value < 8:
            info["status"] = 2
            return 2
        width, height, raw = info["bitmap"]
        rotation, flip = value & 3, value & 4
        dw, dh = (height, width) if rotation & 1 else (width, height)
        output = raw
        if len(raw) != width * height * 4:
            output = bytearray(len(raw))
            for y in range(height):
                for x in range(width):
                    dx, dy = ((x, y), (height - 1 - y, x), (width - 1 - x, height - 1 - y),
                              (y, width - 1 - x))[rotation]
                    dx = dw - 1 - dx if flip else dx
                    start, end = (y * width + x) * 4, (dy * dw + dx) * 4
                    output[end:end + 4] = raw[start:start + 4]
        elif value:
            output = bytearray(len(raw))
            source = memoryview(raw).cast("I")
            target = memoryview(output).cast("I")
            if rotation & 1:
                columns = range(width) if rotation == 1 else range(width - 1, -1, -1)
                reverse = (rotation == 1) != bool(flip)
                for y, x in enumerate(columns):
                    column = source[x::width]
                    target[y * dw:(y + 1) * dw] = column[::-1] if reverse else column
            else:
                rows = range(height) if rotation == 0 else range(height - 1, -1, -1)
                reverse = (rotation == 2) != bool(flip)
                for y, sy in enumerate(rows):
                    row = source[sy * width:(sy + 1) * width]
                    target[y * width:(y + 1) * width] = row[::-1] if reverse else row
        info["bitmap"] = dw, dh, bytes(output)
        info.update(width=dw, height=dh, bounds=(0.0, 0.0, dw, dh))
        return 0

    def image_flags(this, args):
        info = _data(this, "Image")
        if "flags" in info:
            return info["flags"]
        bitmap = info["bitmap"]
        return (0x3002a if any(a < 255 for a in bitmap[2][3::4]) else 0x30020) if bitmap else 0

    def image_status(this, args):
        info = _data(this, "Image")
        value, info["status"] = info["status"], 0
        return value

    _method(image, "load", lambda this, args: this.set("_layer_draw_Image", load_image(to_str(args[0]))), 1)
    _method(image, "Clone", lambda this, args: make_image(_data(this, "Image").copy())
            if _data(this, "Image")["type"] else None)
    _method(image, "GetBounds", lambda this, args: rect_obj(_data(this, "Image").get(
        "bounds", (0, 0, image_size(this, 0), image_size(this, 1)))) if _data(this, "Image")["type"] else None)
    _method(image, "GetWidth", lambda this, args: image_size(this, 0))
    _method(image, "GetHeight", lambda this, args: image_size(this, 1))
    _method(image, "GetHorizontalResolution", lambda this, args: _data(this, "Image").get("dpiX", 96.0 if image_size(this, 0) else 0.0))
    _method(image, "GetVerticalResolution", lambda this, args: _data(this, "Image").get("dpiY", 96.0 if image_size(this, 1) else 0.0))
    _method(image, "GetPixelFormat", lambda this, args: _data(this, "Image").get("format", 0x26200a if image_size(this, 0) else 0))
    _method(image, "GetType", lambda this, args: _data(this, "Image")["type"])
    _method(image, "GetFlags", image_flags)
    _method(image, "GetLastStatus", image_status)
    _method(image, "RotateFlip", rotate_flip, 1)

    def prop(obj, key, default=None):
        value = interp.get_member(obj, key, missing=default)
        return default if value is None else value

    def pair(value, names, convert):
        if not _object(value):
            return None
        first, second = _array(value)[:2] if isinstance(value, TjsArray) and len(value.items) >= 2 else (
            prop(value, names[0]), prop(value, names[1]))
        if isinstance(first, TjsArray):
            vals = tuple(map(convert, _array(first)))
            positions = tuple(map(_real, _array(second)))
            if vals and len(vals) == len(positions) and positions == tuple(sorted(positions)):
                return vals, positions
            return None
        if first is None or second is None:
            return None
        return convert(first), _real(second)

    def brush(value):
        if not _object(value):
            return dict(type=0, color=to_int(value) & 0xffffffff)
        kind = to_int(prop(value, "type", 0))
        result = dict(type=kind)
        if kind == 0:
            result["color"] = to_int(prop(value, "color", 0xffffffff))
        elif kind == 1:
            result.update(hatchStyle=to_int(prop(value, "hatchStyle", 0)),
                          foreColor=to_int(prop(value, "foreColor", 0xffffffff)),
                          backColor=to_int(prop(value, "backColor", 0xff000000)))
        elif kind == 2:
            result.update(bitmap=load_image(to_str(prop(value, "image")))["bitmap"],
                          wrapMode=to_int(prop(value, "wrapMode", 0)))
            if (rect := prop(value, "dstRect")) is not None:
                result["dstRect"] = _fields(interp, rect, _RECT)
        elif kind in (3, 4):
            result["wrapMode"] = to_int(prop(value, "wrapMode", 0))
            if kind == 3:
                points = tuple(_fields(interp, p, ("x", "y")) for p in _array(prop(value, "points")))
                if not points:
                    raise TjsRuntimeError("must set poins")
                result["points"] = points
                if (center := prop(value, "centerPoint")) is not None:
                    result["centerPoint"] = _fields(interp, center, ("x", "y"))
                if (color := prop(value, "centerColor")) is not None:
                    result["centerColor"] = to_int(color)
                if (focus := pair(prop(value, "focusScales"), ("xScale", "yScale"), _real)) is not None:
                    result["focusScales"] = focus
                if colors := _array(prop(value, "surroundColors")):
                    result["surroundColors"] = tuple(map(to_int, colors))
            else:
                result.update(color1=to_int(prop(value, "color1", 0)), color2=to_int(prop(value, "color2", 0)))
                if (start := prop(value, "point1")) is not None:
                    result["point1"] = _fields(interp, start, ("x", "y"))
                    result["point2"] = _fields(interp, prop(value, "point2"), ("x", "y"))
                elif (rect := prop(value, "rect")) is not None:
                    result["rect"] = _fields(interp, rect, _RECT)
                    result["mode"] = to_int(prop(value, "mode", 0))
                    if (angle := prop(value, "angle")) is not None:
                        result["angle"] = _real(angle)
                        result["isAngleScalable"] = to_bool(prop(value, "isAngleScalable", 0))
                else:
                    raise TjsRuntimeError("must set point1,2 or rect")
            options = (("blend", ("blendFactors", "blendPositions"), _real),
                       ("blendBellShape", ("focus", "scale"), _real),
                       ("blendTriangularShape", ("focus", "scale"), _real),
                       ("interpolationColors", ("presetColors", "blendPositions"), to_int))
            for key, fields, convert in options:
                if (parsed := pair(prop(value, key), fields, convert)) is not None:
                    result[key] = parsed
            if (gamma := prop(value, "useGammaCorrection")) is not None:
                result["useGammaCorrection"] = to_bool(gamma)
        else:
            raise TjsRuntimeError("invalid brush type")
        return result

    def pen(value):
        if not _object(value):
            return dict(width=_real(value))
        result = dict(width=_real(prop(value, "width", 1)))
        for key in ("alignment", "dashCap", "dashOffset", "dashStyle", "startCap", "endCap", "lineJoin",
                    "miterLimit", "compoundArray"):
            value_at_key = prop(value, key)
            if value_at_key is None:
                continue
            if isinstance(value_at_key, TjsArray):
                result[key] = tuple(map(_real, _array(value_at_key)))
            elif key in ("startCap", "endCap") and _object(value_at_key):
                result[key] = {name: _real(val) for name in ("width", "height", "filled", "middleInset")
                               if (val := prop(value_at_key, name)) is not None}
                if "filled" in result[key]:
                    result[key]["filled"] = bool(result[key]["filled"])
            else:
                result[key] = (_real if key in ("dashOffset", "miterLimit") else to_int)(value_at_key)
        return result

    appearance = native_type("Appearance", lambda this, args: this.set("_layer_draw_Appearance", []))
    _method(appearance, "clear", lambda this, args: _data(this, "Appearance").clear())

    def add_appearance(this, args, is_pen):
        i = 2 if is_pen else 1
        entry = brush(args[0]), pen(args[1]) if is_pen else None, tuple(_real(_arg(args, j, 0)) for j in (i, i + 1))
        _data(this, "Appearance").append(entry)

    _method(appearance, "addBrush", lambda this, args: add_appearance(this, args, False), 1)
    _method(appearance, "addPen", lambda this, args: add_appearance(this, args, True), 2)

    def new_font(this, args):
        this.set("_layer_draw_Font", [to_str(args[0]), _real(args[1]), to_int(args[2]), False])

    font = native_type("Font", new_font, 3)
    for i, (key, func) in enumerate((("familyName", to_str), ("emSize", _real), ("style", to_int),
                                     ("forceSelfPathDraw", to_bool))):
        _property(font, key, lambda this, j=i: _data(this, "Font")[j],
                  lambda this, value, j=i, f=func: _data(this, "Font").__setitem__(j, f(value)))

    def font_options(values):
        family, size, style, _ = values
        alias = private_faces.get(family.casefold())
        return alias[1] if alias else family, max(1, round(size)), tuple(bool(style & mask) for mask in (1, 2, 4, 8)) + (0,), bool(alias)

    def metrics(values):
        if windows is not None:
            family, size, style, _ = values
            measured = windows.outline_font_metrics(family, size, style)
            if measured is not None:
                native = measured.text_metric
                return tuple(map(float, (native.ascent, native.descent, native.ascent - measured.ascent,
                                         native.descent + measured.descent, native.height)))
        face, size, style, is_file = font_options(values)
        ascent = context.font_ascent(face, size, *style[:2], face_is_file_name=is_file)
        descent = max(0, round(size * 1.2) - ascent)
        return float(ascent), float(descent), 0.0, 0.0, float(ascent + descent)

    for i, key in enumerate(("ascent", "descent", "ascentLeading", "descentLeading", "lineSpacing")):
        _property(font, key, lambda this, j=i: metrics(_data(this, "Font"))[j])

    def add_private_font(this, args):
        nonlocal font_collection
        require(args, 1, "GdiPlus.addPrivateFont")
        name = to_str(args[0])
        try:
            data = read_storage(context, name)
            collection, faces = _font_faces(data, family_names=True)
        except (ValueError, struct.error, TjsRuntimeError) as error:
            raise TjsRuntimeError("cannot open:" + name) from error
        asset = context.font_asset(name)
        if windows is not None:
            font_collection, buffer = windows.add_memory_font(font_collection, data)
            if buffer is not None:
                font_buffers.append(buffer)
        if asset:
            for i, aliases in enumerate(faces):
                for alias in sorted(aliases):
                    private_faces.setdefault(alias.casefold(), (alias, "%d@%s" % (i, asset) if collection else asset))

    def list_fonts(this, args):
        require(args, 1, "GdiPlus.getFontList")
        installed = () if to_bool(args[0]) else windows.font_names() if windows is not None else context.list_fonts()
        return TjsArray([*(alias for alias, path in private_faces.values()), *installed])

    host.static_methods["addPrivateFont"] = NativeFunction("addPrivateFont", add_private_font)
    host.static_methods["getFontList"] = NativeFunction("getFontList", list_fonts)
    context.export("GdiPlus", host)

    for i, name in enumerate(_ENCODERS, 2):
        context.constant("Layer.EncoderValue" + name, i)

    def render_paths(pixels, clip, matrix, smoothing, appearance, commands):
        if windows is not None:
            try:
                return windows.draw_paths(pixels, clip, matrix, smoothing, appearance, commands)
            except GdiError:
                pass
        return raster.draw_paths(pixels, clip, matrix, smoothing, appearance, commands)

    def render_image(pixels, clip, matrix, source, region):
        if windows is not None:
            try:
                return windows.draw_bitmap(pixels, clip, matrix, source, region)
            except GdiError:
                pass
        return raster.draw_bitmap(pixels, clip, matrix, source, region, blit=context.pixels.blit_into)

    def render_metafile(pixels, clip, matrix, raw):
        with TemporaryDirectory(prefix="rpkrkr-draw-") as temp:
            source = Path(temp) / "source.emf"
            source.write_bytes(raw)
            return windows.read_metafile(pixels, clip, matrix, str(source))

    def render_text(pixels, clip, matrix, smoothing, hint, info, app, x, y, text, mode):
        family, size, style, is_file = font_options(info)
        if info[3] and mode == "draw":
            mode = "path"
        if windows is not None and not info[3] and (not is_file or collection_for(info[0])):
            try:
                return windows.text(pixels, clip, matrix, smoothing, hint, info, app, x, y, text, mode, collection_for(info[0]))
            except GdiError:
                pass
        if not text or info[1] <= 0:
            return _EMPTY
        options = {"face_is_file_name": True} if is_file else {}
        if mode == "measure":
            width = context.measure_text_width(family, size, text, bold=style[0], italic=style[1], **options)
            return 0.0, 0.0, float(width or 0), metrics(info)[4]
        mask = context.font_mask(family, size, text, style, hint not in (1, 2), **options)
        if not mask:
            return _EMPTY
        left, top, width, height, alpha = mask
        if mode == "internal":
            return left, top, width, height
        result = None
        strokes = app if mode == "path" else [entry for entry in app if entry[1] is None][:1]
        for brush, pen, (ox, oy) in strokes:
            gx, gy, dw, dh, bitmap = left, top, width, height, alpha
            if pen and width and height:
                radius = min(32, max(1, math.ceil(pen["width"] / 2)))
                dw, dh = width + 2 * radius, height + 2 * radius
                if dw * dh > 16_777_216:
                    raise TjsRuntimeError("Layer.drawPathString glyph mask is too large")
                padded = bytearray(dw * dh)
                for row in range(height):
                    start = (row + radius) * dw + radius
                    padded[start:start + width] = alpha[row * width:(row + 1) * width]
                bitmap = _stroke_mask(padded, dw, dh, radius)
                gx, gy = left - radius, top - radius
            if not dw or not dh:
                continue
            moved = _affine(matrix, raster.translation(x + ox + gx, y + oy + gy))
            sampler = raster.brush_sampler(brush)
            back = raster.inverse(matrix)
            if callable(sampler) and back is None:
                continue

            def color(i, j):
                return sampler(raster.point(back, complex(i + 0.5, j + 0.5))) if callable(sampler) else sampler

            rect = raster.draw_bitmap(pixels, clip, moved, (dw, dh, bitmap), (0, 0, dw, dh), mask=color)
            result = rect if result is None else raster.union(result, rect)
        return result or _EMPTY

    def execute(pixels, clip, view, command):
        kind, values, app, transform, settings = command
        if kind == "clear":
            _clear_pixels(pixels, clip, values)
            return _EMPTY
        matrix = _affine(view, transform)
        if kind == "path":
            return render_paths(pixels, clip, matrix, settings, app, values)
        if kind == "image":
            source, region = values
            return render_image(pixels, clip, matrix, source, region)
        if kind == "metafile" and windows is not None:
            return render_metafile(pixels, clip, matrix, values)
        if kind != "text":
            raise ValueError("Unsupported drawing record operation")
        smoothing, hint = settings
        return render_text(pixels, clip, matrix, smoothing, hint, values[0], app, *values[1:])

    def submit(layer, command, *, full=False, double_update=False):
        pixels = _layer_pixels(context, layer)
        state = state_for(layer)
        rect = execute(pixels, context.layer_clip(layer), state.view, command)
        if state.record is not None:
            if full:
                state.record.clear()
            state.record.append(command)
        update(layer, pixels, () if full else rect, full or state.update)
        if double_update and state.update:
            update(layer, pixels, rect)
        return rect_obj(rect)

    def clear(layer, args):
        require(args, 1, "Layer.clear")
        submit(layer, ("clear", to_int(args[0]), None, _ID, None), full=True)

    def draw_shape(layer, app, commands):
        state = state_for(layer)
        packet = "path", tuple(commands), tuple(_data(app, "Appearance")), state.transform, state.smoothing
        return submit(layer, packet)

    def draw_path(layer, args):
        require(args, 2, "Layer.drawPath")
        return draw_shape(layer, args[0], _data(args[1], "Path"))

    def draw_primitive(layer, args, name):
        require(args, 1 + _SHAPES[name], "Layer." + name)
        return draw_shape(layer, args[0], (get_shape(name, args[1:]),))

    def draw_image(layer, args, name):
        sizes = {"drawImage": 3, "drawImageRect": 7, "drawImageStretch": 9, "drawImageAffine": 12}
        require(args, sizes[name], "Layer." + name)
        if name == "drawImageAffine":
            src, source_bounds = image_descriptor(args[0])
            region = tuple(map(_real, args[1:5]))
            region = region[0] - source_bounds[0], region[1] - source_bounds[1], *region[2:]
            transform = tuple(map(_real, args[6:12]))
            if not to_bool(args[5]):
                a, b, c, d, e, f = transform
                w, h = region[2:]
                transform = (0, 0, 0, 0, a, b) if not w or not h else (
                    (c - a) / w, (d - b) / w, (e - a) / h, (f - b) / h, a, b)
        else:
            index = 4 if name == "drawImageStretch" else 2
            src, source_bounds = image_descriptor(args[index])
            if src is None:
                return rect_obj(_EMPTY)
            region = (0, 0, *src[:2]) if name == "drawImage" else tuple(map(_real, args[index + 1:index + 5]))
            if name == "drawImage":
                transform = raster.translation(_real(args[0] + source_bounds[0]), _real(args[1] + source_bounds[1]))
            else:
                region = region[0] - source_bounds[0], region[1] - source_bounds[1], *region[2:]
                transform = raster.translation(*map(_real, args[:2]))
            if name == "drawImageStretch":
                w, h = region[2:]
                transform = ((_real(args[2]) / w if w else 0), 0, 0, (_real(args[3]) / h if h else 0), *transform[4:])
        if src is None:
            return rect_obj(_EMPTY)
        state = state_for(layer)
        packet = "image", (src, region), None, _affine(state.transform, transform), None
        return submit(layer, packet, double_update=name == "drawImage")

    def text_call(layer, args, mode):
        require(args, 5 if mode in ("draw", "path") else 2, "Layer.drawString" if mode == "draw" else "Layer." + {
            "path": "drawPathString", "measure": "measureString", "internal": "measureStringInternal",
        }[mode])
        info = tuple(_data(args[0], "Font"))
        state = state_for(layer)
        if mode in ("draw", "path"):
            app = tuple(_data(args[1], "Appearance"))
            x, y, text = _real(args[2]), _real(args[3]), to_str(args[4]).split("\0")[0]
            packet = "text", (info, x, y, text, mode), app, state.transform, (state.smoothing, state.hint)
            return submit(layer, packet)
        return rect_obj(render_text(LayerPixels(1, 1), None, _ID, state.smoothing, state.hint, info, (),
                                    0.0, 0.0, to_str(args[1]).split("\0")[0], mode))

    def redraw(layer):
        state = state_for(layer)
        if state.record is None:
            return 0
        pixels = _layer_pixels(context, layer)
        clip = context.layer_clip(layer)
        replacement = LayerPixels(pixels.width, pixels.height, pixels.data if clip else None)
        if clip:
            _clear_pixels(replacement, clip, 0)
        for command in state.record:
            execute(replacement, clip, state.view, command)
        pixels.replace_data(replacement.data)
        update(layer, pixels)
        return 1

    def set_record(layer, args):
        state = state_for(layer)
        if to_bool(args[0]):
            if state.record is None:
                state.record = []
        else:
            state.record = None

    def get_record(layer, args):
        if not redraw(layer):
            return None
        source = _layer_pixels(context, layer)
        commands = state_for(layer).record
        if windows is not None:
            try:
                raw = encode_metafile(commands)
                return make_image(metafile_info(raw))
            except (OSError, ValueError, GdiError):
                pass
        result = LayerPixels(source.width, source.height)
        for command in commands:
            execute(result, None, _ID, command)
        return make_image(dict(bitmap=_snapshot(result), status=0, type=2))

    def encode_metafile(commands):
        with TemporaryDirectory(prefix="rpkrkr-draw-") as temp:
            target = Path(temp) / "record.emf"
            windows.record(str(target), commands, collection_for)
            return target.read_bytes()

    def save_record(layer, args):
        require(args, 1, "Layer.saveRecord")
        state = state_for(layer)
        if state.record is None:
            return 0
        try:
            emf = None
            if windows is not None:
                try:
                    emf = encode_metafile(state.record)
                except (OSError, ValueError, GdiError):
                    pass
            with storage.storage_output(to_str(args[0])) as target:
                if emf is not None:
                    target.write(emf)
                else:
                    encoder = json.JSONEncoder(ensure_ascii=True, separators=(",", ":"), default=_json_encode)
                    target.write(_RECORD_HEADER)
                    for chunk in encoder.iterencode(state.record):
                        target.write(chunk.encode("ascii"))
        except (OSError, ValueError, KeyError):
            return 0
        return redraw(layer)

    def load_record(layer, args):
        require(args, 1, "Layer.loadRecord")
        name = to_str(args[0])
        try:
            with storage.storage_open(storage.find_storage(name) or name) as source:
                recorded = source.read(len(_RECORD_HEADER)) == _RECORD_HEADER
                if recorded:
                    commands = json.load(source, object_hook=_json_decode)
                elif windows is not None:
                    source.seek(0)
                    raw = source.read()
                    try:
                        metafile_info(raw)
                        commands = [("metafile", raw, None, _ID, None)]
                        recorded = True
                    except (OSError, ValueError, GdiError):
                        pass
            if not recorded:
                image = load_image(name)["bitmap"]
                commands = [("image", (image, (0, 0, *image[:2])), None, _ID, None)]
            _validate_record(commands)
            previous = state_for(layer).record
            state_for(layer).record = commands
            try:
                redraw(layer)
            except (OSError, ValueError, KeyError, TypeError, OverflowError, IndexError, RuntimeError):
                state_for(layer).record = previous
                return 0
        except (OSError, ValueError, KeyError, TypeError, TjsRuntimeError):
            return 0
        # The upstream method changes the recording successfully but returns false.
        return 0

    def save_image(layer, args):
        require(args, 1, "Layer.saveImage")
        filename, mime = to_str(args[0]), to_str(_arg(args, 1, "image/bmp"))
        if mime not in ("image/bmp", "image/png", "image/jpeg", "image/gif", "image/tiff"):
            raise TjsRuntimeError("unknown format:" + mime)
        pixels = _layer_pixels(context, layer)
        options_arg = _arg(args, 2)
        options = {}
        if _object(options_arg):
            for key in ("compression", "scanmethod", "version", "render", "tansform", "quality", "depth"):
                if (value := prop(options_arg, key)) is not None:
                    options[key] = to_int(value)
        try:
            if windows is not None:
                with TemporaryDirectory(prefix="rpkrkr-draw-") as temp:
                    output = Path(temp) / "image"
                    if not windows.encode(str(output), pixels, mime, options):
                        return 0
                    with output.open("rb") as stream, storage.storage_output(filename) as target:
                        while chunk := stream.read(256 * 1024):
                            target.write(chunk)
            else:
                if mime == "image/tiff" and options.get("compression", 6) not in (-1, 6):
                    return 0
                with storage.storage_output(filename) as target:
                    write_image(pixels, target, mime, options)
        except (OSError, ValueError, KeyError, ImportError, RuntimeError, TypeError, AttributeError):
            return 0
        return 1

    def color_regions(layer, args):
        require(args, 1, "Layer.getColorRegionRects")
        pixels = _layer_pixels(context, layer)
        if windows is not None:
            try:
                return TjsArray(TjsArray(list(rect)) for rect in windows.color_region_rects(pixels, to_int(args[0])))
            except (GdiError, AttributeError):
                pass
        color = bytes(raster.rgba(to_int(args[0])))
        rows = []
        start_y, previous = 0, ()
        for y in range(pixels.height + 1):
            runs = []
            if y < pixels.height:
                row = y * pixels.width * 4
                x = 0
                while x < pixels.width:
                    if pixels.data[row + x * 4:row + x * 4 + 4] != color:
                        x += 1
                        continue
                    start = x
                    x += 1
                    while x < pixels.width and pixels.data[row + x * 4:row + x * 4 + 4] == color:
                        x += 1
                    runs.append((start, x - start))
            if tuple(runs) != previous:
                rows.extend(TjsArray([float(x), float(start_y), float(w), float(y - start_y)]) for x, w in previous)
                start_y, previous = y, tuple(runs)
        return TjsArray(rows)

    for name, key in (("updateWhenDraw", "update"), ("smoothingMode", "smoothing"), ("textRenderingHint", "hint")):
        change = (lambda v: int(to_int(v) != 0)) if key == "update" else to_int
        context.property("Layer." + name, lambda this, args, k=key: getattr(state_for(this), k),
                         lambda this, args, k=key, f=change: setattr(state_for(this), k, f(args[0])))
    context.property("Layer.record", lambda this, args: int(state_for(this).record is not None), set_record)

    def transform_layer(layer, args, field, action):
        state = state_for(layer)
        current = getattr(state, field)
        require(args, {"reset": 0, "rotate": 1, "set": 1, "scale": 2, "translate": 2}[action], "Layer transform")
        if action == "reset":
            value = _ID
        elif action == "set":
            if not _object(args[0]):
                return
            value = matrix_value(args[0])
            if value == current:
                return
        else:
            if action == "rotate":
                matrix = raster.rotation(_real(args[0]))
            elif action == "scale":
                matrix = _real(args[0]), 0, 0, _real(args[1]), 0, 0
            else:
                matrix = raster.translation(*map(_real, args[:2]))
            value = _affine(matrix, current)
        setattr(state, field, tuple(map(_real, value)))
        if field == "view":
            redraw(layer)

    for field, suffix in (("view", "ViewTransform"), ("transform", "Transform")):
        for action in ("set", "reset", "rotate", "scale", "translate"):
            context.method("Layer." + action + suffix, lambda layer, args, f=field, a=action: transform_layer(layer, args, f, a))
    for name in _SHAPES:
        context.method("Layer." + name, lambda layer, args, n=name: draw_primitive(layer, args, n))
    for name in ("drawImage", "drawImageRect", "drawImageStretch", "drawImageAffine"):
        context.method("Layer." + name, lambda layer, args, n=name: draw_image(layer, args, n))
    for name, mode in (("drawString", "draw"), ("drawPathString", "path"), ("measureString", "measure"),
                       ("measureStringInternal", "internal")):
        context.method("Layer." + name, lambda layer, args, m=mode: text_call(layer, args, m))
    for name, callback in (("clear", clear), ("drawPath", draw_path), ("getRecordImage", get_record),
                           ("redrawRecord", lambda layer, args: redraw(layer)), ("saveRecord", save_record),
                           ("loadRecord", load_record), ("saveImage", save_image), ("getColorRegionRects", color_regions)):
        context.method("Layer." + name, callback)

    def uninstall():
        if any(not obj.invalid for obj in objects):
            return False
        for layer in tuple(layers):
            layer.delete("_layer_draw_state")
        private_faces.clear()
        if windows is not None:
            release_windows()
        return True

    return uninstall


def _clear_pixels(pixels, clip, argb):
    color = bytes(raster.rgba(argb))
    data = pixels.writable_data()
    if clip is None:
        data[:] = color * (pixels.width * pixels.height)
        return
    left, top, right, bottom = pixels.bounds(clip)
    if left < right:
        segment = color * (right - left)
        for y in range(top, bottom):
            first = (y * pixels.width + left) * 4
            data[first:first + len(segment)] = segment


def _validate_record(commands):
    if not isinstance(commands, list):
        raise ValueError("Invalid drawing record")

    def bitmap(source):
        w, h, raw = source
        if type(w) is not int or type(h) is not int or min(w, h) < 1 or w * h > 16_777_216:
            raise ValueError("Invalid drawing record dimensions")
        if not isinstance(raw, bytes) or len(raw) != w * h * 4:
            raise ValueError("Invalid drawing record bitmap")

    for kind, values, app, matrix, settings in commands:
        if len(matrix) != 6 or not all(math.isfinite(v) for v in matrix):
            raise ValueError("Invalid drawing record matrix")
        if kind == "image":
            bitmap(values[0])
        elif kind in ("path", "text"):
            for brush, pen, offset in app:
                if brush["type"] == 2:
                    bitmap(brush["bitmap"])


def _stroke_mask(data, width, height, radius):
    def extreme(source, size, lines, step, stride, better):
        result = bytearray(len(source))
        for line in range(lines):
            queue = deque()
            start = line * stride
            for i in range(-radius, size + radius):
                value = source[start + i * step] if 0 <= i < size else 0
                while queue and better(value, queue[-1][0]):
                    queue.pop()
                queue.append((value, i))
                if queue[0][1] < i - 2 * radius:
                    queue.popleft()
                if i >= radius:
                    result[start + (i - radius) * step] = queue[0][0]
        return result

    low = extreme(extreme(data, width, height, 1, width, int.__lt__), height, width, width, 1, int.__lt__)
    high = extreme(extreme(data, width, height, 1, width, int.__gt__), height, width, width, 1, int.__gt__)
    return bytes(hi - lo for hi, lo in zip(high, low))


PLUGINS = (PythonPlugin("layerexdraw.dll", install),)
