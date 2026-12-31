"""GDI+ rendering used by layerExDraw on Windows desktop."""

from contextlib import ExitStack, contextmanager
import ctypes as c
from .legacy_layer_draw import GdiError
from .layer_draw_raster import translation
from .agg_svg_geometry import _affine


_PTR = c.c_void_p
_INT = c.c_int
_UINT = c.c_uint32
_REAL = c.c_float
_OUT = c.POINTER(_PTR)
_ARGB = 0x26200a


class _Point(c.Structure):
    _fields_ = (("x", _REAL), ("y", _REAL))


class _Rect(c.Structure):
    _fields_ = (("x", _REAL), ("y", _REAL), ("w", _REAL), ("h", _REAL))

    def values(self):
        return self.x, self.y, self.w, self.h


class _RectI(c.Structure):
    _fields_ = (("x", _INT), ("y", _INT), ("w", _INT), ("h", _INT))


class _Startup(c.Structure):
    _fields_ = (("version", _UINT), ("debug", _PTR), ("no_thread", _INT), ("no_codecs", _INT))


class _Guid(c.Structure):
    _fields_ = (("a", _UINT), ("b", c.c_uint16), ("c", c.c_uint16), ("d", c.c_ubyte * 8))


_ENCODERS = {
    "image/bmp": 0, "image/jpeg": 1, "image/gif": 2, "image/tiff": 5, "image/png": 6,
}


class _EncoderParam(c.Structure):
    _fields_ = (("guid", _Guid), ("count", _UINT), ("kind", _UINT), ("value", _PTR))


class _EncoderParams(c.Structure):
    _fields_ = (("count", _UINT), ("values", _EncoderParam * 7))


def _guid(value):
    from uuid import UUID

    return _Guid.from_buffer_copy(UUID(value).bytes_le)


_ENCODER_PROPERTIES = {
    "compression": "e09d739d-ccd4-44ee-8eba-3fbf8be4fc58",
    "scanmethod": "3a4e2661-3109-4e56-8536-42c156e7dcfa",
    "version": "24d18c76-814a-41a4-bf53-1c219cccf797",
    "render": "6d42c53a-229a-4825-8bb7-5c99e2b9a8b8",
    "tansform": "8d0eb2d1-a58e-4ea8-aa14-108074b7b6f9",
    "quality": "1d5be4b5-fa4a-452d-9cdd-5db35105e7eb",
    "depth": "66087055-ad66-4c7c-9a18-38a2310b8337",
}


class GdiPlus:
    def __init__(self):
        self.dll = c.WinDLL("gdiplus")
        token = c.c_size_t()
        startup = self.dll.GdiplusStartup
        startup.argtypes = (c.POINTER(c.c_size_t), c.POINTER(_Startup), _PTR)
        code = startup(c.byref(token), c.byref(_Startup(1)), None)
        if code:
            raise GdiError("GdiplusStartup returned %d" % code)
        self.token = token
        self.functions = {}

    def fn(self, name, *types):
        callback = self.functions.get(name)
        if callback is None:
            callback = getattr(self.dll, "Gdip" + name)
            callback.restype, callback.argtypes = _INT, types
            self.functions[name] = callback
        return callback

    @staticmethod
    def outline_font_metrics(family, size, style):
        from ..tjs.font_metrics import _font_dc, _outline_metrics

        with _font_dc(family[:31], int(size), style & 1, style & 2, style & 4, style & 8) as dc:
            return _outline_metrics(dc)

    def shutdown(self):
        if self.token:
            callback = self.dll.GdiplusShutdown
            callback.argtypes, callback.restype = (c.c_size_t,), None
            callback(self.token)
            self.token = None

    def status(self, name, types, *args):
        return self.fn(name, *types)(*args)

    def create(self, resources, name, types, args, release, *, out_first=False):
        handle = _PTR()
        values = (c.byref(handle), *args) if out_first else (*args, c.byref(handle))
        signature = (_OUT, *types) if out_first else (*types, _OUT)
        code = self.status(name, signature, *values)
        if code or not handle:
            raise GdiError("%s returned %d" % (name, code))
        resources.callback(self.status, release, (_PTR,), handle)
        return handle

    def bitmap(self, resources, width, height, rgba):
        # GDI+ owns the graphics object but borrows this BGRA byte buffer.
        if min(width, height) < 1 or width * height > 16_777_216 or len(rgba) != width * height * 4:
            raise ValueError("Invalid drawing bitmap")
        data = bytearray(rgba)
        data[::4], data[2::4] = data[2::4], data[::4]
        buffer = (c.c_ubyte * len(data)).from_buffer(data)
        image = self.create(resources, "CreateBitmapFromScan0", (_INT, _INT, _INT, _INT, _PTR),
                            (width, height, width * 4, _ARGB, buffer), "DisposeImage")
        return image, buffer, data

    def load_file(self, resources, filename):
        return self.create(resources, "LoadImageFromFile", (c.c_wchar_p,), (filename,), "DisposeImage")

    def image_info(self, image):
        result = {}
        for key, name, kind in (("flags", "Flags", _UINT), ("type", "Type", _INT),
                                ("format", "PixelFormat", _INT), ("dpiX", "HorizontalResolution", _REAL),
                                ("dpiY", "VerticalResolution", _REAL), ("width", "Width", _UINT),
                                ("height", "Height", _UINT)):
            value = kind()
            self.status("GetImage" + name, (_PTR, _PTR), image, c.byref(value))
            result[key] = value.value
        rect, unit = _Rect(), _INT()
        self.status("GetImageBounds", (_PTR, _PTR, _PTR), image, c.byref(rect), c.byref(unit))
        divisor = {3: 72, 4: 1, 5: 300, 6: 25.4}.get(unit.value)
        x, y, w, h = rect.values()
        if divisor:
            h, y = h * result["dpiY"] / divisor, y * result["dpiY"] / divisor
            w, x = w * result["dpiX"] / divisor, x * result["dpiX"] / divisor
        result["bounds"] = x, y, w, h
        return result

    def inspect_file(self, filename):
        with ExitStack() as resources:
            image = self.load_file(resources, filename)
            return self.image_info(image)

    def read_metafile(self, pixels, clip, matrix, filename):
        from .layer_draw_raster import bounds, point, rectangle

        with self.canvas(pixels, clip) as (resources, graphics):
            image = self.load_file(resources, filename)
            info = self.image_info(image)
            x, y, w, h = info["bounds"]
            self.transform(resources, graphics, matrix)
            self.status("DrawImageRect", (_PTR, _PTR, _REAL, _REAL, _REAL, _REAL), graphics, image, x, y, w, h)
        return bounds(point(matrix, p) for p in rectangle(info["bounds"]))

    def matrix(self, resources, matrix):
        return self.create(resources, "CreateMatrix2", (_REAL,) * 6, matrix, "DeleteMatrix")

    def transform(self, resources, graphics, matrix):
        handle = self.matrix(resources, matrix)
        self.status("SetWorldTransform", (_PTR, _PTR), graphics, handle)
        return handle

    @contextmanager
    def canvas(self, pixels, clip):
        with ExitStack() as resources:
            image, buffer, data = self.bitmap(resources, pixels.width, pixels.height, pixels.data)
            graphics = self.create(resources, "GetImageGraphicsContext", (_PTR,), (image,), "DeleteGraphics")
            if clip is not None:
                x, y, right, bottom = pixels.bounds(clip)
                self.status("SetClipRectI", (_PTR, _INT, _INT, _INT, _INT, _INT),
                            graphics, x, y, right - x, bottom - y, 0)
            yield resources, graphics
            self.status("Flush", (_PTR, _INT), graphics, 1)
            data[::4], data[2::4] = data[2::4], data[::4]
            pixels.writable_data()[:] = data

    def path(self, resources, commands):
        path = self.create(resources, "CreatePath", (_INT,), (0,), "DeletePath")
        single = {
            "drawLine": "AddPathLine", "drawBezier": "AddPathBezier",
            "drawRectangle": "AddPathRectangle", "drawArc": "AddPathArc",
            "drawEllipse": "AddPathEllipse", "drawPie": "AddPathPie",
        }
        sequence = {
            "drawLines": "AddPathLine2", "drawPolygon": "AddPathPolygon", "drawBeziers": "AddPathBeziers",
            "drawCurve": "AddPathCurve", "drawCurve2": "AddPathCurve2", "drawCurve3": "AddPathCurve3",
            "drawClosedCurve": "AddPathClosedCurve", "drawClosedCurve2": "AddPathClosedCurve2",
            "drawRectangles": "AddPathRectangles",
        }
        for name, args in commands:
            if name in single:
                self.status(single[name], (_PTR, *(_REAL,) * len(args)), path, *args)
            elif name in ("startFigure", "closeFigure"):
                self.status("StartPathFigure" if name == "startFigure" else "ClosePathFigure", (_PTR,), path)
            elif args[0]:
                cls = _Rect if name == "drawRectangles" else _Point
                values = (cls * len(args[0]))(*(cls(*p) for p in args[0]))
                extra = (_INT, _INT, _REAL) if name == "drawCurve3" else (_REAL,) * (len(args) - 1)
                self.status(sequence[name], (_PTR, _PTR, _INT, *extra), path, values, len(values), *args[1:])
        return path

    def brush(self, resources, paint):
        def create(name, types, *args):
            return self.create(resources, name, types, args, "DeleteBrush")

        kind = paint["type"]
        if kind == 0:
            return create("CreateSolidFill", (_UINT,), paint["color"])
        if kind == 1:
            return create("CreateHatchBrush", (_INT, _UINT, _UINT),
                          paint["hatchStyle"], paint["foreColor"], paint["backColor"])
        if kind == 2:
            image, buffer, data = self.bitmap(resources, *paint["bitmap"])
            if "dstRect" in paint:
                return create("CreateTexture2", (_PTR, _INT, *(_REAL,) * 4),
                              image, paint["wrapMode"], *paint["dstRect"])
            return create("CreateTexture", (_PTR, _INT), image, paint["wrapMode"])
        wrap = paint["wrapMode"]
        if kind == 3:
            points = (_Point * len(paint["points"]))(*(_Point(*p) for p in paint["points"]))
            brush = create("CreatePathGradient", (_PTR, _INT, _INT), points, len(points), wrap)
            prefix = "SetPathGradient"
            if "centerColor" in paint:
                self.status(prefix + "CenterColor", (_PTR, _UINT), brush, paint["centerColor"])
            if "centerPoint" in paint:
                self.status(prefix + "CenterPoint", (_PTR, _PTR), brush, c.byref(_Point(*paint["centerPoint"])))
            if "focusScales" in paint:
                self.status(prefix + "FocusScales", (_PTR, _REAL, _REAL), brush, *paint["focusScales"])
            if values := paint.get("surroundColors"):
                wrapped = (_UINT * len(values))(*values)
                self.status(prefix + "SurroundColorsWithCount", (_PTR, _PTR, _PTR),
                            brush, wrapped, c.byref(_INT(len(values))))
        else:
            prefix = "SetLine"
            colors = paint["color1"], paint["color2"]
            if "point1" in paint:
                brush = create("CreateLineBrush", (_PTR, _PTR, _UINT, _UINT, _INT),
                               c.byref(_Point(*paint["point1"])), c.byref(_Point(*paint["point2"])), *colors, wrap)
            else:
                rect = c.byref(_Rect(*paint["rect"]))
                if "angle" in paint:
                    brush = create("CreateLineBrushFromRectWithAngle", (_PTR, _UINT, _UINT, _REAL, _INT, _INT),
                                   rect, *colors, paint["angle"], paint.get("isAngleScalable", False), wrap)
                else:
                    brush = create("CreateLineBrushFromRect", (_PTR, _UINT, _UINT, _INT, _INT),
                                   rect, *colors, paint["mode"], wrap)
        if "blend" in paint:
            factors, positions = paint["blend"]
            count = len(factors)
            self.status(prefix + "Blend", (_PTR, _PTR, _PTR, _INT), brush,
                        (_REAL * count)(*factors), (_REAL * count)(*positions), count)
        for key, suffix in (("blendBellShape", "SigmaBlend"), ("blendTriangularShape", "LinearBlend")):
            if key in paint:
                self.status(prefix + suffix, (_PTR, _REAL, _REAL), brush, *paint[key])
        if "useGammaCorrection" in paint:
            self.status(prefix + "GammaCorrection", (_PTR, _INT), brush, paint["useGammaCorrection"])
        if "interpolationColors" in paint:
            colors, positions = paint["interpolationColors"]
            count = len(colors)
            self.status(prefix + "PresetBlend", (_PTR, _PTR, _PTR, _INT), brush,
                        (_UINT * count)(*colors), (_REAL * count)(*positions), count)
        return brush

    def pen(self, resources, brush, paint):
        pen = self.create(resources, "CreatePen2", (_PTR, _REAL, _INT),
                          (brush, paint["width"], 0), "DeletePen")
        options = {"alignment": "Mode", "dashCap": "DashCap197819", "dashOffset": "DashOffset",
                   "dashStyle": "DashStyle", "lineJoin": "LineJoin", "miterLimit": "MiterLimit",
                   "startCap": "StartCap", "endCap": "EndCap"}
        for key, value in paint.items():
            if key == "compoundArray" or key == "dashStyle" and isinstance(value, (tuple, list)):
                suffix = "CompoundArray" if key == "compoundArray" else "DashArray"
                self.status("SetPen" + suffix, (_PTR, _PTR, _INT), pen, (_REAL * len(value))(*value), len(value))
            elif key in ("startCap", "endCap") and isinstance(value, dict):
                width, height = (value.get(name, paint["width"]) for name in ("width", "height"))
                arrow = self.create(resources, "CreateAdjustableArrowCap", (_REAL, _REAL, _INT),
                                    (height, width, value.get("filled", True)), "DeleteCustomLineCap")
                if "middleInset" in value:
                    self.status("SetAdjustableArrowCapMiddleInset", (_PTR, _REAL), arrow, value["middleInset"])
                self.status("SetPenCustom" + options[key], (_PTR, _PTR), pen, arrow)
            elif key in options:
                type_ = _REAL if key in ("miterLimit", "dashOffset") else _INT
                self.status("SetPen" + options[key], (_PTR, type_), pen, value)
        return pen

    def paint_path(self, resources, graphics, transform, smoothing, appearance, path):
        from .layer_draw_raster import EMPTY_RECT, union

        self.status("SetSmoothingMode", (_PTR, _INT), graphics, smoothing)
        result = None
        for paint, style, offset in appearance:
            with ExitStack() as temporary:
                try:
                    matrix = self.transform(temporary, graphics, _affine(transform, translation(*offset)))
                    brush = self.brush(temporary, paint)
                    pen = self.pen(temporary, brush, style) if style is not None else None
                except GdiError:
                    continue
                self.status("DrawPath" if pen else "FillPath", (_PTR, _PTR, _PTR), graphics, pen or brush, path)
                rect = _Rect()
                self.status("GetPathWorldBounds", (_PTR, _PTR, _PTR, _PTR), path, c.byref(rect), matrix, pen)
                value = rect.values()
                if result is None:
                    result = value
                else:
                    # The original GDI+ wrapper resolves RectF::Union through
                    # overload conversions to INT, truncating both edges.
                    left, top = int(min(result[0], value[0])), int(min(result[1], value[1]))
                    right = int(max(result[0] + result[2], value[0] + value[2]))
                    bottom = int(max(result[1] + result[3], value[1] + value[3]))
                    result = float(left), float(top), float(right - left), float(bottom - top)
        return result or EMPTY_RECT

    def draw_paths(self, pixels, clip, transform, smoothing, appearance, commands):
        with self.canvas(pixels, clip) as (resources, graphics):
            path = self.path(resources, commands)
            return self.paint_path(resources, graphics, transform, smoothing, appearance, path)

    def paint_bitmap(self, resources, graphics, transform, source, region):
        from .layer_draw_raster import bounds, point, rectangle

        sx, sy, w, h = region
        image, buffer, data = self.bitmap(resources, *source)
        self.transform(resources, graphics, transform)
        dst = (_Point * 3)(_Point(0, 0), _Point(w, 0), _Point(0, h))
        self.status("DrawImagePointsRect", (_PTR, _PTR, _PTR, _INT, *(_REAL,) * 4, _INT, _PTR, _PTR, _PTR),
                    graphics, image, dst, 3, sx, sy, w, h, 2, None, None, None)
        return bounds(point(transform, p) for p in rectangle((0, 0, w, h)))

    def draw_bitmap(self, pixels, clip, transform, source, region):
        with self.canvas(pixels, clip) as (resources, graphics):
            return self.paint_bitmap(resources, graphics, transform, source, region)

    def paint_text(self, resources, graphics, transform, smoothing, hint, font, appearance, x, y, text, mode,
                   font_collection=None):
        from .layer_draw_raster import EMPTY_RECT, bounds, point, rectangle

        family, size, style, _ = font
        font_family = self.create(resources, "CreateFontFamilyFromName", (c.c_wchar_p, _PTR),
                                  (family, font_collection), "DeleteFontFamily")
        if mode == "path":
            path = self.path(resources, ())
            self.status("AddPathString", (_PTR, c.c_wchar_p, _INT, _PTR, _INT, _REAL, _PTR, _PTR),
                        path, text, -1, font_family, style, size, c.byref(_Rect(x, y, 0, 0)), None)
            return self.paint_path(resources, graphics, transform, smoothing, appearance, path)
        handle = self.create(resources, "CreateFont", (_PTR, _REAL, _INT, _INT),
                             (font_family, size, style, 2), "DeleteFont")
        self.status("SetTextRenderingHint", (_PTR, _INT), graphics, hint)
        result = _Rect()
        if mode == "draw":
            brush_info = next((info for info in appearance if info[1] is None), None)
            if brush_info is None:
                return EMPTY_RECT
            paint, _, (dx, dy) = brush_info
            box = _Rect(x + dx, y + dy, 0, 0)
            self.transform(resources, graphics, transform)
            brush = self.brush(resources, paint)
            self.status("DrawString", (_PTR, c.c_wchar_p, _INT, _PTR, _PTR, _PTR, _PTR),
                        graphics, text, -1, handle, c.byref(box), None, brush)
        else:
            box = _Rect(x, y, 0, 0)
        self.status("MeasureString", (_PTR, c.c_wchar_p, _INT, _PTR, _PTR, _PTR, _PTR, _PTR, _PTR),
                    graphics, text, -1, handle, c.byref(box), None, c.byref(result), None, None)
        if mode == "internal" and text:
            fmt = self.create(resources, "CreateStringFormat", (_INT, _INT), (0, 0), "DeleteStringFormat")
            area = self.create(resources, "CreateRegion", (), (), "DeleteRegion")
            utf16_count = len(text.encode("utf-16-le", "surrogatepass")) // 2
            count = (_INT * 2)(0, utf16_count)
            self.status("SetStringFormatMeasurableCharacterRanges", (_PTR, _INT, _PTR), fmt, 1, count)
            self.status("MeasureCharacterRanges", (_PTR, c.c_wchar_p, _INT, _PTR, _PTR, _PTR, _INT, _PTR),
                        graphics, text, -1, handle, c.byref(result), fmt, 1, c.byref(area))
            self.status("GetRegionBounds", (_PTR, _PTR, _PTR), area, graphics, c.byref(result))
        return bounds(point(transform, p) for p in rectangle(result.values()))

    def text(self, pixels, clip, transform, smoothing, hint, font, appearance, x, y, text, mode, collection=None):
        with self.canvas(pixels, clip) as (resources, graphics):
            return self.paint_text(resources, graphics, transform, smoothing, hint, font,
                                   appearance, x, y, text, mode, collection)

    def record(self, filename, commands, collection_for):
        dll = c.WinDLL("gdi32")
        dll.CreateCompatibleDC.argtypes, dll.CreateCompatibleDC.restype = (_PTR,), _PTR
        dll.DeleteDC.argtypes, dll.DeleteDC.restype = (_PTR,), _INT
        with ExitStack() as resources:
            dc = dll.CreateCompatibleDC(None)
            if not dc:
                raise GdiError("Could not create metafile context")
            resources.callback(dll.DeleteDC, dc)
            image = self.create(resources, "RecordMetafileFileName",
                                (c.c_wchar_p, _PTR, _INT, _PTR, _INT, c.c_wchar_p),
                                (filename, dc, 4, None, 2, None), "DisposeImage")
            graphics = self.create(resources, "GetImageGraphicsContext", (_PTR,), (image,), "DeleteGraphics")
            for kind, values, app, matrix, settings in commands:
                with ExitStack() as draw_resources:
                    if kind == "clear":
                        self.status("GraphicsClear", (_PTR, _UINT), graphics, values)
                    elif kind == "path":
                        path = self.path(draw_resources, values)
                        self.paint_path(draw_resources, graphics, matrix, settings, app, path)
                    elif kind == "image":
                        source, region = values
                        self.paint_bitmap(draw_resources, graphics, matrix, source, region)
                    elif kind == "text":
                        font, x, y, text, mode = values
                        self.paint_text(draw_resources, graphics, matrix, *settings, font,
                                        app, x, y, text, "path" if font[3] else mode, collection_for(font[0]))
                    else:
                        raise GdiError("A loaded metafile requires the portable recording container")

    def add_memory_font(self, collection, data):
        if collection is None:
            collection = _PTR()
            status = self.status("NewPrivateFontCollection", (_OUT,), c.byref(collection))
            if status:
                return None, None
        buffer = c.create_string_buffer(data)
        status = self.status("PrivateAddMemoryFont", (_PTR, _PTR, _INT), collection, buffer, len(data))
        return collection, buffer if status == 0 else None

    def release_fonts(self, collection):
        self.status("DeletePrivateFontCollection", (_OUT,), c.byref(collection))

    def font_names(self):
        collection = _PTR()
        if self.status("NewInstalledFontCollection", (_OUT,), c.byref(collection)):
            return []
        try:
            count = _INT()
            self.status("GetFontCollectionFamilyCount", (_PTR, _PTR), collection, c.byref(count))
            families = (_PTR * count.value)()
            actual = _INT()
            self.status("GetFontCollectionFamilyList", (_PTR, _INT, _PTR, _PTR),
                        collection, count, families, c.byref(actual))
            result = []
            for family in families[:actual.value]:
                try:
                    name = c.create_unicode_buffer(32)
                    if not self.status("GetFamilyName", (_PTR, _PTR, c.c_uint16), family, name, 0):
                        result.append(name.value)
                finally:
                    self.status("DeleteFontFamily", (_PTR,), family)
            return result
        finally:
            # GdipNewInstalledFontCollection returns a process-owned view.
            pass

    def color_region_rects(self, pixels, argb):
        with ExitStack() as resources:
            region = self.create(resources, "CreateRegion", (), (), "DeleteRegion")
            self.status("SetEmpty", (_PTR,), region)
            color = bytes((argb >> 16 & 255, argb >> 8 & 255, argb & 255, argb >> 24 & 255))
            for y in range(pixels.height):
                row = y * pixels.width * 4
                x = 0
                while x < pixels.width:
                    if pixels.data[row + x * 4:row + x * 4 + 4] != color:
                        x += 1
                        continue
                    left = x
                    x += 1
                    while x < pixels.width and pixels.data[row + x * 4:row + x * 4 + 4] == color:
                        x += 1
                    rect = _RectI(left, y, x - left, 1)
                    self.status("CombineRegionRectI", (_PTR, _PTR, _INT), region, c.byref(rect), 2)
            matrix = self.matrix(resources, (1, 0, 0, 1, 0, 0))
            count = _INT()
            self.status("GetRegionScansCount", (_PTR, _PTR, _PTR), region, c.byref(count), matrix)
            values = (_RectI * count.value)()
            capacity = _INT(count.value)
            self.status("GetRegionScansI", (_PTR, _PTR, _PTR, _PTR), region, values, c.byref(capacity), matrix)
            return [tuple(map(float, (value.x, value.y, value.w, value.h))) for value in values[:capacity.value]]

    def encode(self, filename, pixels, mime, options):
        if mime not in _ENCODERS:
            return False
        encoder = _guid("557cf4%02x-1a04-11d3-9a73-0000f81ef32e" % _ENCODERS[mime])
        values = []
        params = _EncoderParams()
        for name, key in _ENCODER_PROPERTIES.items():
            option = options.get(name, 24 if name == "depth" else -1)
            if option >= 0:
                value = _UINT(option)
                values.append(value)
                params.values[params.count] = _EncoderParam(_guid(key), 1, 4, c.cast(c.byref(value), _PTR))
                params.count += 1
        with ExitStack() as resources:
            image, buffer, data = self.bitmap(resources, pixels.width, pixels.height, pixels.data)
            return self.status("SaveImageToFile", (_PTR, c.c_wchar_p, _PTR, _PTR),
                               image, filename, c.byref(encoder), c.byref(params)) == 0


def gdi_plus():
    try:
        return GdiPlus()
    except (AttributeError, OSError, GdiError):
        return None
