"""Optional synchronous native kernels for the portable RGBA plane."""

import os
import sys
from array import array
from functools import lru_cache
from pathlib import Path
from struct import error as StructError
from threading import Lock, current_thread, main_thread

try:
    import ctypes
except ImportError:
    ctypes = None


_MIN_PIXELS = 64
_PARALLEL_PIXELS = 512 * 1024
_ADDITIVE_PARALLEL_PIXELS = 256 * 1024
_WEIGHTED_WORK_BYTES = 32 * 1024 * 1024
_MAPPED_AXIS_LIMIT = 32 * 1024
_EXTRANS_MIN_PIXELS = 1024
_EXTRANS_MAX_RECORDS = 512 * 1024
_FLAT_IMAGE_LIMIT = 16 * 1024 * 1024
_parallel_slot = Lock()


class _NativePixels:
    def __init__(self, library):
        abi = library.rpkrkr_pixels_abi
        abi.argtypes, abi.restype = (), ctypes.c_uint32
        if abi() != 1:
            raise OSError("Unsupported layer pixel library ABI")
        ptr, size, integer = ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int
        rect = (ptr, size, ptr, size, size, size)
        signatures = {
            "rgb": (None, *rect, integer, integer, integer),
            "opaque_over": (None, *rect, size, integer),
            "alpha": (None, *rect, integer),
            "nearest": (None, ptr, size, ptr, ptr, ptr, size, size, integer, integer),
            "box_blur": (integer, ptr, ptr, size, size, size, size, size, size, size, size, integer, integer),
        }
        for name, (result, *arguments) in signatures.items():
            fn = getattr(library, "rpkrkr_pixels_" + name)
            fn.argtypes, fn.restype = arguments, result
            setattr(self, name, fn)
        self.over = getattr(library, "rpkrkr_pixels_over", None)
        if self.over is not None:
            self.over.argtypes, self.over.restype = (*rect, integer, integer), None
        self.additive = getattr(library, "rpkrkr_pixels_additive", None)
        if self.additive is not None:
            self.additive.argtypes, self.additive.restype = (*rect, integer, integer), None
        self.layer_alpha_over_fixed = getattr(library, "rpkrkr_pixels_layer_alpha_over_fixed", None)
        if self.layer_alpha_over_fixed is not None:
            self.layer_alpha_over_fixed.argtypes, self.layer_alpha_over_fixed.restype = (*rect, integer), None
        self.mapped_lerp = getattr(library, "rpkrkr_pixels_mapped_lerp", None)
        if self.mapped_lerp is not None:
            self.mapped_lerp.argtypes = (ptr, ptr, ptr, *((ctypes.c_int32,) * 9), ptr, ptr,
                                         ctypes.c_uint32, ctypes.c_uint32, ptr)
            self.mapped_lerp.restype = integer
        self.extrans_spans = getattr(library, "rpkrkr_pixels_extrans_spans", None)
        if self.extrans_spans is not None:
            self.extrans_spans.argtypes = (ptr, ptr, ptr, *((ctypes.c_int32,) * 10),
                                           ctypes.c_uint32, ctypes.c_uint32, ctypes.c_int32, ptr, ctypes.c_int32)
            self.extrans_spans.restype = integer
        self.extrans_ripple = getattr(library, "rpkrkr_pixels_extrans_ripple", None)
        if self.extrans_ripple is not None:
            self.extrans_ripple.argtypes = (ptr, ptr, ptr, *((ctypes.c_int32,) * 12),
                                            ctypes.c_uint32, ctypes.c_int32, ctypes.c_int32, ctypes.c_uint32,
                                            ptr, ptr)
            self.extrans_ripple.restype = integer
        self.stretch_copy_aa = getattr(library, "rpkrkr_pixels_stretch_copy_aa", None)
        if self.stretch_copy_aa is not None:
            self.stretch_copy_aa.argtypes = (ptr, ptr, *((ctypes.c_int32,) * 12))
            self.stretch_copy_aa.restype = integer
        self.shrink_copy = getattr(library, "rpkrkr_pixels_shrink_copy", None)
        if self.shrink_copy is not None:
            self.shrink_copy.argtypes = (ptr, ptr, *((ctypes.c_uint32,) * 8), ptr, size, ptr, size)
            self.shrink_copy.restype = integer
        self.btoa_rect = getattr(library, "rpkrkr_pixels_btoa_rect", None)
        if self.btoa_rect is not None:
            self.btoa_rect.argtypes = (ptr, size, ptr, size, size, size, ctypes.c_uint, ctypes.c_uint)
            self.btoa_rect.restype = integer
        self.ooze_color = getattr(library, "rpkrkr_pixels_ooze_color", None)
        if self.ooze_color is not None:
            self.ooze_color.argtypes = (ptr, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32)
            self.ooze_color.restype = integer
        self.draw_bitmap_rgba = getattr(library, "rpkrkr_pixels_draw_bitmap_rgba", None)
        if self.draw_bitmap_rgba is not None:
            self.draw_bitmap_rgba.argtypes = (ptr, ptr, *((ctypes.c_uint32,) * 8), ptr, ctypes.c_uint32)
            self.draw_bitmap_rgba.restype = integer
        self.photoshop = getattr(library, "rpkrkr_pixels_photoshop", None)
        if self.photoshop is not None:
            self.photoshop.argtypes, self.photoshop.restype = (*rect, integer, integer), None
        self.photoshop_soft_light = getattr(library, "rpkrkr_pixels_photoshop_soft_light", None)
        if self.photoshop_soft_light is not None:
            self.photoshop_soft_light.argtypes, self.photoshop_soft_light.restype = (*rect, integer, ptr), None
        self.bilinear = getattr(library, "rpkrkr_pixels_bilinear", None)
        if self.bilinear is not None:
            self.bilinear.argtypes = (ptr, size, ptr, size, size, size, size, size, ctypes.c_int32, ctypes.c_int32,
                                      size, size, size, size, size, size, integer, integer, integer)
            self.bilinear.restype = None
        self.weighted_resample = getattr(library, "rpkrkr_pixels_weighted_resample", None)
        if self.weighted_resample is not None:
            self.weighted_resample.argtypes = (ptr, size, ptr, size, *((ctypes.c_int32,) * 10),
                                               integer, integer, integer, integer, size)
            self.weighted_resample.restype = integer
        self.weighted = getattr(library, "rpkrkr_pixels_weighted", None)
        if self.weighted is not None:
            self.weighted.argtypes = (ptr, size, ptr, size, size, size, size, size, ptr, size, ptr, size,
                                      size, size, integer, integer)
            self.weighted.restype = integer
        self.affine = getattr(library, "rpkrkr_pixels_affine", None)
        if self.affine is not None:
            self.affine.argtypes = (ptr, size, ptr, size, ptr, ptr, ptr, ptr, ctypes.c_double,
                                    integer, integer, integer, integer, ptr)
            self.affine.restype = None
        u32 = ctypes.c_uint32
        for name, result, arguments in (
            ("color_key", None, (ptr, size, u32)),
            ("diff_rgba", u32, (ptr, ptr, u32, u32, integer, u32, u32, ptr)),
            ("fast_shrink", None, (ptr, ptr, u32, u32, u32, u32, u32, u32)),
            ("alpha_box_u8", integer, (ptr, ptr, u32, u32, u32)),
            ("png_unfilter", integer, (ptr, ptr, u32, u32, u32, u32, u32)),
            ("bmp_dither", integer, (ptr, ptr, u32, u32, u32)),
        ):
            fn = getattr(library, "rpkrkr_pixels_" + name, None)
            if fn is not None:
                fn.argtypes, fn.restype = arguments, result
            setattr(self, name, fn)
        self.perspective_spans = getattr(library, "rpkrkr_pixels_perspective_spans", None)
        if self.perspective_spans is not None:
            u32 = ctypes.c_uint32
            self.perspective_spans.argtypes = (ptr, ptr, u32, u32, u32, u32, ptr, size)
            self.perspective_spans.restype = integer
        self.modulate_rgba = getattr(library, "rpkrkr_pixels_modulate_rgba", None)
        if self.modulate_rgba is not None:
            real = ctypes.c_double
            self.modulate_rgba.argtypes = (ptr, size, real, real, real)
            self.modulate_rgba.restype = integer
        self.grayscale = getattr(library, "rpkrkr_pixels_grayscale", None)
        if self.grayscale is not None:
            self.grayscale.argtypes, self.grayscale.restype = (ptr, size, size, size), None
        self.convert_alpha = getattr(library, "rpkrkr_pixels_convert_alpha", None)
        if self.convert_alpha is not None:
            self.convert_alpha.argtypes, self.convert_alpha.restype = (ptr, size, size, size, integer), None
        self.straight_alpha_for_blit = getattr(library, "rpkrkr_pixels_straight_alpha_for_blit", None)
        if self.straight_alpha_for_blit is not None:
            self.straight_alpha_for_blit.argtypes = (ptr, size, size, size)
            self.straight_alpha_for_blit.restype = None
        self.flip_horizontal = getattr(library, "rpkrkr_pixels_flip_horizontal", None)
        if self.flip_horizontal is not None:
            self.flip_horizontal.argtypes, self.flip_horizontal.restype = (ptr, size, size, size), None
        self.nine_patch = getattr(library, "rpkrkr_pixels_nine_patch", None)
        if self.nine_patch is not None:
            self.nine_patch.argtypes = (*rect, size, size, size, size, integer, integer)
            self.nine_patch.restype = None
        self.gamma = getattr(library, "rpkrkr_pixels_gamma", None)
        if self.gamma is not None:
            self.gamma.argtypes, self.gamma.restype = (ptr, size, size, size, ptr, integer), None
        self.lightness_rgb = getattr(library, "rpkrkr_pixels_lightness_rgb", None)
        if self.lightness_rgb is not None:
            self.lightness_rgb.argtypes, self.lightness_rgb.restype = (ptr, size, size, size, ptr, integer), None
        self.fill = getattr(library, "rpkrkr_pixels_fill", None)
        if self.fill is not None:
            self.fill.argtypes, self.fill.restype = (ptr, size, size, size, ctypes.c_uint32, integer, integer), None
        self.mask = getattr(library, "rpkrkr_pixels_mask", None)
        if self.mask is not None:
            self.mask.argtypes, self.mask.restype = (*rect, size, integer), None
        self.glyph_paint = getattr(library, "rpkrkr_pixels_glyph_paint", None)
        if self.glyph_paint is not None:
            self.glyph_paint.argtypes = (*rect, size, ctypes.c_uint32, integer, integer, integer, integer, ptr)
            self.glyph_paint.restype = None
        self.glyph_shadow = getattr(library, "rpkrkr_pixels_glyph_shadow", None)
        if self.glyph_shadow is not None:
            self.glyph_shadow.argtypes, self.glyph_shadow.restype = (ptr, ptr, size, size, integer, integer, integer), None
        self.box_blur_workspace = getattr(library, "rpkrkr_pixels_box_blur_workspace", None)
        if self.box_blur_workspace is not None:
            _, *blur_arguments = signatures["box_blur"]
            self.box_blur_workspace.argtypes = (*blur_arguments, ptr, size)
            self.box_blur_workspace.restype = integer


@lru_cache(maxsize=1)
def _native_library():
    if (ctypes is None or sys.platform == "emscripten" or "RENPY_EMSCRIPTEN" in os.environ
            or os.environ.get("RPKRKR_PIXELS_NATIVE") == "0"):
        return None
    for candidate in _library_candidates():
        try:
            # CDLL releases the GIL for the duration of each synchronous call.
            return _NativePixels(ctypes.CDLL(os.fspath(candidate) if candidate is not None else None))
        except (AttributeError, OSError):
            continue
    return None


def _library_candidates():
    platform = os.environ.get("RENPY_PLATFORM", "")
    if sys.platform == "ios" or platform.startswith("ios"):
        yield None
        return
    if (sys.platform == "android" or hasattr(sys, "getandroidapilevel") or "ANDROID_PRIVATE" in os.environ
            or platform.startswith("android")):
        yield "librpkrkr_layer_pixels.so"
        return

    targets = {
        "win32": ("windows-x86_64", "rpkrkr_layer_pixels.dll"),
        "darwin": ("mac-universal", "librpkrkr_layer_pixels.dylib"),
        "linux": ("linux-x86_64", "librpkrkr_layer_pixels.so"),
    }
    if sys.platform not in targets:
        return
    platform, filename = targets[sys.platform]
    runtime = "py%d-%s" % (sys.version_info.major, platform)
    if sys.executable and os.path.isabs(sys.executable):
        yield Path(sys.executable).resolve().with_name(filename)
    renpy = sys.modules.get("renpy")
    base = getattr(getattr(renpy, "config", None), "renpy_base", None)
    if base and os.path.isabs(base):
        yield Path(base) / "lib" / runtime / filename
    yield Path(__file__).resolve().parents[2] / "sdk" / "lib" / runtime / filename


def _pointer(data, offset):
    if type(data) is bytes:
        return ctypes.cast(data, ctypes.c_void_p).value + offset
    # Keep writable buffers exported until the native call returns.
    return ctypes.byref(ctypes.c_ubyte.from_buffer(data, offset))


def _fits_rectangle(data, stride, offset, width, height):
    return _fits_rows(data, stride, offset, width * 4, height)


def _fits_rows(data, stride, offset, row_bytes, height):
    return (stride > 0 and offset >= 0 and offset % stride + row_bytes <= stride
            and offset + (height - 1) * stride + row_bytes <= len(data))


def _web_kernels():
    if ((sys.platform == "emscripten" or "RENPY_EMSCRIPTEN" in os.environ)
            and os.environ.get("RPKRKR_PIXELS_NATIVE") != "0"):
        from . import layer_pixels_web
        return layer_pixels_web
    return None


@lru_cache(maxsize=1)
def _parallel_desktop():
    if (sys.platform not in ("win32", "darwin", "linux") or hasattr(sys, "getandroidapilevel")
            or "ANDROID_PRIVATE" in os.environ or "RENPY_EMSCRIPTEN" in os.environ
            or os.environ.get("RENPY_PLATFORM", "").startswith(("ios", "android"))):
        return False
    affinity = getattr(os, "sched_getaffinity", None)
    if affinity is not None:
        try:
            return len(affinity(0)) >= 2
        except OSError:
            pass
    available = getattr(os, "process_cpu_count", os.cpu_count)
    return (available() or 1) >= 2


def _parallel_ready(width, height, threshold=_PARALLEL_PIXELS):
    return (width * height >= threshold and height >= 16
            and current_thread() is main_thread() and _parallel_desktop())


@lru_cache(maxsize=1)
def _pixel_worker():
    try:
        from concurrent.futures import ThreadPoolExecutor
    except ImportError:
        return None

    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="rpkrkr-pixels")
    try:
        executor.submit(lambda: None).result()
    except RuntimeError:
        executor.shutdown()
        return None
    return executor


def _run_parallel(kernel, upper, lower):
    if not _parallel_slot.acquire(blocking=False):
        return None
    try:
        worker = _pixel_worker()
        if worker is None:
            return None
        try:
            pending = worker.submit(kernel, *lower)
        except RuntimeError:
            return None
        try:
            first = kernel(*upper)
        finally:
            try:
                second = pending.result()
            except KeyboardInterrupt:
                # The worker can still own the destination export while the
                # calling thread is interrupted. Wait until it has finished.
                pending.result()
                raise
        return first, second
    finally:
        _parallel_slot.release()


def _blend_rectangle(name, target, target_stride, target_offset, source, source_stride, source_offset,
                     width, height, *options, parallel_pixels=_PARALLEL_PIXELS, lookup=None):
    if min(width, height) <= 0 or width * height < _MIN_PIXELS:
        return False
    if (target is source or type(target) is not bytearray
            or type(source) not in (bytes, bytearray)
            or not _fits_rectangle(target, target_stride, target_offset, width, height)
            or not _fits_rectangle(source, source_stride, source_offset, width, height)):
        return False
    web = _web_kernels()
    if web is not None:
        if width * height < web.MIN_PIXELS:
            return False
        dest_end = target_offset + (height - 1) * target_stride + width * 4
        source_end = source_offset + (height - 1) * source_stride + width * 4
        with memoryview(target)[target_offset:dest_end] as output, memoryview(source)[source_offset:source_end] as raw:
            args = (target_stride, source_stride, width, height, *options)
            if lookup is not None:
                return web.run(name, output, raw, args, lookup=lookup())[0]
            return web.run(name, output, raw, args)[0]
    api = _native_library()
    if api is None:
        return False
    kernel = getattr(api, name)
    if kernel is None:
        return False
    if lookup is not None:
        table = lookup()
        options = (*options, _pointer(table, 0))
    dest_pointer, source_pointer = _pointer(target, target_offset), _pointer(source, source_offset)
    if _parallel_ready(width, height, parallel_pixels):
        rows = height // 2
        upper = (dest_pointer, target_stride, source_pointer, source_stride, width, rows, *options)
        lower = (_pointer(target, target_offset + rows * target_stride), target_stride,
                 _pointer(source, source_offset + rows * source_stride), source_stride, width, height - rows,
                 *options)
        if _run_parallel(kernel, upper, lower) is not None:
            return True
    kernel(dest_pointer, target_stride, source_pointer, source_stride, width, height, *options)
    return True


def rgb(target, target_stride, target_offset, source, source_stride, source_offset,
        width, height, operation, opacity, *, composite=False):
    if type(operation) is not int or type(opacity) is not int or not 0 <= opacity <= 255:
        return False
    return _blend_rectangle("rgb", target, target_stride, target_offset, source, source_stride, source_offset,
                            width, height, operation, opacity, composite)


def photoshop(target, target_stride, target_offset, source, source_stride, source_offset,
              width, height, operation, opacity):
    if (type(operation) is not int or not 13 <= operation <= 28
            or type(opacity) is not int or not 0 <= opacity <= 255):
        return False
    if operation == 20:
        from .layer_pixels import _soft_light_table

        return _blend_rectangle("photoshop_soft_light", target, target_stride, target_offset,
                                source, source_stride, source_offset, width, height, opacity,
                                lookup=_soft_light_table)
    return _blend_rectangle("photoshop", target, target_stride, target_offset,
                            source, source_stride, source_offset, width, height, operation, opacity)


def opaque_over(target, target_stride, target_offset, source, source_stride, source_offset,
                width, height, target_x, opacity):
    if type(opacity) is not int or not 0 <= opacity <= 255:
        return False
    return _blend_rectangle("opaque_over", target, target_stride, target_offset,
                            source, source_stride, source_offset, width, height, target_x, opacity)


def alpha(target, target_stride, target_offset, source, source_stride, source_offset,
          width, height, opacity):
    if type(opacity) is not int or not 0 <= opacity <= 255:
        return False
    return _blend_rectangle("alpha", target, target_stride, target_offset, source, source_stride, source_offset,
                            width, height, opacity)


def over(target, target_stride, target_offset, source, source_stride, source_offset,
         width, height, opacity, *, fixed_point=False):
    if type(opacity) is not int or not 0 <= opacity <= 255:
        return False
    return _blend_rectangle("over", target, target_stride, target_offset, source, source_stride, source_offset,
                            width, height, opacity, int(fixed_point))


def additive(target, target_stride, target_offset, source, source_stride, source_offset,
             width, height, opacity, face, hold_alpha):
    if (type(opacity) is not int or not 0 <= opacity <= 255 or type(face) is not int
            or face not in (1, 4) or type(hold_alpha) not in (bool, int)):
        return False
    return _blend_rectangle("additive", target, target_stride, target_offset, source, source_stride, source_offset,
                            width, height, opacity, face == 1 or bool(hold_alpha),
                            parallel_pixels=_ADDITIVE_PARALLEL_PIXELS)


def layer_alpha_over(target, target_stride, target_offset, source, source_stride, source_offset,
                     width, height, opacity):
    if type(opacity) is not int or not 0 <= opacity <= 255:
        return False
    return _blend_rectangle("layer_alpha_over_fixed", target, target_stride, target_offset,
                            source, source_stride, source_offset, width, height,
                            opacity)


def mapped_axes_fit(width, height):
    return max(width, height) <= _MAPPED_AXIS_LIMIT


def mapped_lerp(target, first, second, size, bounds, origin, effect_width, columns, rows, color, ratio, *,
                coverage, sample_block=1):
    width, height = size
    left, top, right, bottom = bounds
    count = (right - left) * (bottom - top)
    plane_size = width * height
    geometry = (*size, *bounds, *origin, effect_width)
    if (count < _MIN_PIXELS or not 0 < plane_size <= 16_777_216 or sys.byteorder != "little"
            or any(type(value) is not int or not -(1 << 31) <= value < (1 << 31) for value in geometry)
            or width <= 0 or height <= 0 or left < 0 or top < 0 or left >= right or top >= bottom
            or right > effect_width or not (0 <= left + origin[0] < right + origin[0] <= width)
            or not (0 <= top + origin[1] < bottom + origin[1] <= height)
            or not 0 <= color <= 0xffffffff or not 0 <= ratio <= 255
            or not mapped_axes_fit(right - left, bottom - top)
            or type(sample_block) is not int or sample_block < 1
            or len(columns) != right - left or len(rows) != bottom - top
            or (coverage is not None and (type(coverage) is not bytes or len(coverage) != 65536))
            or target is first or target is second
            or any(type(plane) is not array or plane.typecode != "I" or plane.itemsize != 4
                   or len(plane) != plane_size for plane in (target, first, second))):
        return False
    web = _web_kernels()
    if web is not None:
        # Each call transfers full image planes. Leave small clips and sparse
        # block sampling to the grouped Python path.
        samples = ((len(columns) + sample_block - 1) // sample_block
                   * ((len(rows) + sample_block - 1) // sample_block))
        if (count < web.MIN_PIXELS or count * 4 < plane_size or samples < max(2048, plane_size // 64)
                or plane_size * 12 + (len(columns) + len(rows) * 2) * 4
                + len(coverage or b"") > web.MAX_BYTES):
            return False
        kernel = None
    else:
        kernel = getattr(_native_library(), "mapped_lerp", None)
        if kernel is None:
            return False
    try:
        sample_x = array("i", columns)
        sample_y = array("i", (value for row in rows for value in row))
        if web is not None:
            maps = sample_x.tobytes() + sample_y.tobytes() + (coverage or b"")
    except (OverflowError, MemoryError):
        return False
    if sample_x.itemsize != 4 or sample_y.itemsize != 4 or len(sample_y) != len(rows) * 2:
        return False
    if web is not None:
        with (memoryview(target).cast("B") as dest, memoryview(first).cast("B") as source,
              memoryview(second).cast("B") as other):
            return web.run("mapped_lerp", dest, source, (*geometry, color, ratio, int(coverage is not None)),
                           columns=maps, rows=other)[0]
    return bool(kernel(_pointer(target, 0), _pointer(first, 0), _pointer(second, 0), *geometry,
                       _pointer(sample_x, 0), _pointer(sample_y, 0), color, ratio,
                       _pointer(coverage, 0) if coverage is not None else None))


def _extrans_blit(name, target, first, second, geometry, metadata_bytes, prepare):
    width, height, left, top, right, bottom, ox, oy, w, h = geometry
    plane_size = width * height
    count = (right - left) * (bottom - top)
    if (sys.byteorder != "little" or count < _EXTRANS_MIN_PIXELS
            or any(type(value) is not int or not -(1 << 31) <= value < (1 << 31) for value in geometry)
            or min(width, height, w, h) < 1 or max(plane_size, w * h) > 16_777_216
            or not (0 <= left < right <= w and 0 <= top < bottom <= h)
            or not (0 <= left + ox < right + ox <= width and 0 <= top + oy < bottom + oy <= height)
            or target is first or target is second
            or any(type(plane) is not array or plane.typecode != "I" or plane.itemsize != 4
                   or len(plane) != plane_size for plane in (target, first, second))):
        return False
    web = _web_kernels()
    if web is not None:
        if (count < web.MIN_PIXELS or count * 4 < plane_size
                or plane_size * 12 + metadata_bytes > web.MAX_BYTES or not web.supports_optional(name)):
            return False
    else:
        kernel = getattr(_native_library(), name, None)
        if kernel is None:
            return False
    try:
        options, columns, lookup = prepare()
        if columns.itemsize != 4 or (lookup is not None and lookup.itemsize != 4):
            return False
        if lookup is None:
            if len(columns) % 9 or len(columns) * 4 > metadata_bytes:
                return False
            call_options = (*geometry, *options, len(columns) // 9)
        else:
            call_options = (*geometry, *options)
        if web is not None:
            with (memoryview(target).cast("B") as dest, memoryview(first).cast("B") as source,
                  memoryview(second).cast("B") as other, memoryview(columns).cast("B") as vector):
                if lookup is None:
                    return web.run(name, dest, source, call_options, columns=vector, rows=other)[0]
                with memoryview(lookup).cast("B") as moves:
                    return web.run(name, dest, source, call_options, columns=vector, rows=other, lookup=moves)[0]
        if lookup is None:
            return bool(kernel(_pointer(target, 0), _pointer(first, 0), _pointer(second, 0),
                               *geometry, *options, _pointer(columns, 0) if columns else None, len(columns) // 9))
        return bool(kernel(_pointer(target, 0), _pointer(first, 0), _pointer(second, 0),
                           *call_options, _pointer(columns, 0), _pointer(lookup, 0)))
    except (OverflowError, MemoryError):
        return False


def extrans_spans(target, first, second, size, bounds, origin, effect_size, color, white, *, wrap, spans):
    left, top, right, bottom = bounds
    columns = (right + 63) // 64 - left // 64 if wrap else 2
    records = (bottom - top) * columns
    if (not 0 < records <= _EXTRANS_MAX_RECORDS or type(wrap) is not bool
            or not all(type(value) is int and 0 <= value <= 0xffffffff for value in (color, white))):
        return False

    def prepare():
        return (color, white, int(wrap)), array("i", (value for span in spans for value in span)), None

    return _extrans_blit("extrans_spans", target, first, second, (*size, *bounds, *origin, *effect_size),
                         records * 36, prepare)


def extrans_ripple(target, first, second, size, bounds, origin, effect_size, center, ratio,
                   *, transparent, margin, period, steps):
    w, h = effect_size
    cx, cy = center
    mask = period * 32 - 1
    if (not (0 <= cx < w and 0 <= cy < h) or period not in (16, 32, 64, 128)
            or not all(type(n) is int for n in (cx, cy, ratio, margin))
            or not 0 <= ratio <= 255 or not 0 <= margin < (1 << 31) or type(transparent) is not bool):
        return False
    directions = max(cx, w - cx) * max(cy, h - cy)

    def prepare():
        grid, moves = steps()
        if len(grid) != directions or len(moves) != (mask + 1) * 2:
            raise OverflowError
        return (*center, ratio, int(transparent), margin, mask), grid, moves

    return _extrans_blit("extrans_ripple", target, first, second, (*size, *bounds, *origin, *effect_size),
                         directions * 4 + (mask + 1) * 8, prepare)


def stretch_copy_aa(target, source, target_size, source_size, target_rect, source_rect):
    """Render the already clipped layerExAreaAverage rectangles when a kernel is available."""
    width, height = target_size
    swidth, sheight = source_size
    dx, dy, dw, dh = target_rect
    sx, sy, sw, sh = source_rect
    args = (*target_size, *source_size, *target_rect, *source_rect)
    work = max(dw * dh, sw * sh)
    planes = width * height, swidth * sheight
    if (type(target) is not bytearray or type(source) not in (bytes, bytearray) or source is target
            or any(type(value) is not int or not 0 <= value < (1 << 31) for value in args)
            or work < _MIN_PIXELS or min(dw, dh, sw, sh) <= 0
            or min(planes) < 1 or max(planes) > 16_777_216
            or dx + dw > width or dy + dh > height or sx + sw > swidth or sy + sh > sheight
            or len(target) != planes[0] * 4 or len(source) != planes[1] * 4):
        return False
    web = _web_kernels()
    if web is not None:
        # The bridge transfers both whole planes even when the rectangles are clipped.
        if (work < web.MIN_PIXELS or work * 8 < sum(planes)
                or len(target) + len(source) > web.MAX_BYTES):
            return False
        return web.run("stretch_copy_aa", target, source, args)[0]
    kernel = getattr(_native_library(), "stretch_copy_aa", None)
    return bool(kernel(_pointer(target, 0), _pointer(source, 0), *args)) if kernel is not None else False


def perspective_spans(target, source, target_size, source_size, work, prepare):
    if (work < _MIN_PIXELS or type(target) is not bytearray or type(source) not in (bytes, bytearray)
            or target is source or len(target) != target_size[0] * target_size[1] * 4
            or len(source) != source_size[0] * source_size[1] * 4):
        return False
    web = _web_kernels()
    if web is not None:
        limit = web.MAX_BYTES - len(target) - len(source)
        if (work < web.MIN_PIXELS or work * 32 < len(target) + len(source) or limit < 40
                or not web.supports_optional("perspective_spans")):
            return False
    else:
        kernel = getattr(_native_library(), "perspective_spans", None)
        if kernel is None:
            return False
        limit = _WEIGHTED_WORK_BYTES
    try:
        commands = prepare(limit)
    except (MemoryError, OverflowError, StructError):
        return False
    if not commands:
        return commands is not None
    args = *target_size, *source_size
    if web is not None:
        return web.run("perspective_spans", target, source, args, columns=commands)[0]
    return bool(kernel(_pointer(target, 0), _pointer(source, 0), *args, _pointer(commands, 0), len(commands)))


def _pack_shrink_axis(axis, source_size):
    starts = array("I")
    taps = array("I")
    mask = 0xffffffff
    for total, entries in axis:
        starts.extend((total & mask, len(taps) // 3))
        for index, alpha, color in entries:
            if alpha and 0 <= index < source_size:
                taps.extend((index, alpha & mask, color & mask))
    starts.append(len(taps) // 3)
    starts.extend(taps)
    return starts


def shrink_copy(target, source, target_size, source_size, rect, horizontal, vertical):
    width, height = target_size
    swidth, sheight = source_size
    left, top, dw, dh = rect
    plane_sizes = width * height, swidth * sheight
    args = (*target_size, *source_size, *rect)
    if (type(target) is not bytearray or type(source) not in (bytes, bytearray) or target is source
            or sys.byteorder != "little" or min(plane_sizes) < 1 or max(plane_sizes) > 16_777_216
            or any(type(value) is not int or not 0 <= value < (1 << 31) for value in args)
            or min(dw, dh) < 1 or left + dw > width or top + dh > height
            or len(horizontal) != dw or len(vertical) != dh
            or len(target) != plane_sizes[0] * 4 or len(source) != plane_sizes[1] * 4):
        return False
    web = _web_kernels()
    kernel = getattr(_native_library(), "shrink_copy", None) if web is None else None
    if web is None and kernel is None:
        return False
    x_count = sum(len(entries) for _, entries in horizontal)
    y_count = sum(len(entries) for _, entries in vertical)
    work = x_count * y_count
    metadata_bytes = (2 * (dw + dh + 1) + 3 * (x_count + y_count)) * 4
    if work < _MIN_PIXELS or metadata_bytes > _WEIGHTED_WORK_BYTES:
        return False
    if web is not None and (work < web.MIN_PIXELS or work * 8 < sum(plane_sizes)
                            or len(target) + len(source) + metadata_bytes > web.MAX_BYTES):
        return False
    try:
        x_map, y_map = _pack_shrink_axis(horizontal, swidth), _pack_shrink_axis(vertical, sheight)
    except (OverflowError, MemoryError):
        return False
    if x_map.itemsize != 4 or y_map.itemsize != 4:
        return False
    if web is not None:
        with memoryview(x_map).cast("B") as x_bytes, memoryview(y_map).cast("B") as y_bytes:
            return web.run("shrink_copy", target, source, args, columns=x_bytes, rows=y_bytes)[0]
    return bool(kernel(_pointer(target, 0), _pointer(source, 0), *args,
                       _pointer(x_map, 0), len(x_map), _pointer(y_map, 0), len(y_map)))


def btoa_rect(target, stride, offset, source, source_stride, source_offset, width, height, mode, threshold):
    if (type(target) is not bytearray or type(source) not in (bytes, bytearray) or target is source
            or min(width, height) < 1 or width * height < _MIN_PIXELS
            or mode not in (0, 1, 2) or not 0 <= threshold <= 255
            or not _fits_rows(target, stride, offset, width * 4, height)
            or not _fits_rows(source, source_stride, source_offset, width * 4, height)):
        return False
    web = _web_kernels()
    if web is not None:
        if width * height < web.MIN_PIXELS:
            return False
        dest_end = offset + (height - 1) * stride + width * 4
        source_end = source_offset + (height - 1) * source_stride + width * 4
        with memoryview(target)[offset:dest_end] as dest, memoryview(source)[source_offset:source_end] as src:
            return web.run("btoa_rect", dest, src, (stride, source_stride, width, height, mode, threshold))[0]
    kernel = getattr(_native_library(), "btoa_rect", None)
    return bool(kernel(_pointer(target, offset), stride, _pointer(source, source_offset), source_stride,
                       width, height, mode, threshold)) if kernel is not None else False


def ooze_color(target, width, height, levels):
    count = width * height
    if (type(target) is not bytearray or min(width, height, levels) < 1 or count < _MIN_PIXELS
            or len(target) != count * 4 or count * 5 > 32 * 1024 * 1024):
        return False
    levels = min(levels, count)
    web = _web_kernels()
    if web is not None:
        if count < web.MIN_PIXELS or count * 9 > web.MAX_BYTES:
            return False
        return web.run("ooze_color", target, None, (width, height, levels))[0]
    kernel = getattr(_native_library(), "ooze_color", None)
    return bool(kernel(_pointer(target, 0), width, height, levels)) if kernel is not None else False


def _draw_bitmap_sum_mode():
    version = sys.version_info[:2]
    if (sys.implementation.name == "cpython" and version in ((3, 12), (3, 14))
            and sys.float_info.radix == 2 and sys.float_info.mant_dig == 53):
        return 1
    return 0


def draw_bitmap_rgba(target, source, size, source_size, bounds, inverse, region):
    width, height = size
    sw, sh = source_size
    left, top, right, bottom = bounds
    count = (right - left) * (bottom - top)
    planes = width * height, sw * sh
    geometry = (*size, *source_size, *bounds)
    options = (*inverse, *region)
    sum_mode = _draw_bitmap_sum_mode()
    if (type(target) is not bytearray or type(source) is not bytes or sum_mode != 1
            or any(type(n) is not int or not 0 <= n < (1 << 31) for n in geometry)
            or min(planes) < 1 or max(planes) > 16_777_216 or count < _MIN_PIXELS
            or not (0 <= left < right <= width and 0 <= top < bottom <= height)
            or len(target) != planes[0] * 4 or len(source) != planes[1] * 4
            or len(inverse) != 6 or len(region) != 4 or min(region[2:]) <= 0
            or any(type(n) not in (int, float) or not -2**512 <= n <= 2**512 for n in options)):
        return False
    web = _web_kernels()
    if web is not None:
        if (count < web.MIN_PIXELS or count * 8 < sum(planes)
                or len(target) + len(source) + 80 > web.MAX_BYTES):
            return False
        return web.run("draw_bitmap_rgba", target, source, (*geometry, options, sum_mode))[0]
    kernel = getattr(_native_library(), "draw_bitmap_rgba", None)
    if kernel is None:
        return False
    coefficients = (ctypes.c_double * 10)(*options)
    return bool(kernel(_pointer(target, 0), _pointer(source, 0), *geometry, coefficients, sum_mode))


def _axis_offsets(start, stop, origin, length, output, limit, stride, address_size):
    skip = (1 << (address_size * 8)) - 1
    samples = (origin + position * length // output for position in range(start, stop))
    return array("Q" if address_size == 8 else "I",
                 (sample * stride if 0 <= sample < limit else skip for sample in samples))


def nearest(target, source, raw, src, dest, clip, operation, opacity):
    left, top, right, bottom = clip
    width, height = right - left, bottom - top
    if (min(width, height) <= 0 or width * height < _MIN_PIXELS or type(operation) is not int
            or type(opacity) is not int):
        return False
    web = _web_kernels()
    api = _native_library() if web is None else None
    output = target.data
    if ((api is None and (web is None or width * height < web.MIN_PIXELS))
            or type(output) is not bytearray or type(raw) not in (bytes, bytearray)
            or len(output) != target.width * target.height * 4 or len(raw) != source.width * source.height * 4):
        return False
    sx, sy, sw, sh = src
    dx, dy, dw, dh = dest
    address_size = 4 if web is not None else ctypes.sizeof(ctypes.c_size_t)
    try:
        columns = _axis_offsets(left - dx, right - dx, sx, sw, dw, source.width, 4, address_size)
        rows = _axis_offsets(top - dy, bottom - dy, sy, sh, dh, source.height, source.width * 4, address_size)
    except (MemoryError, OverflowError):
        return False
    target.independ("data")
    output = target.data
    if output is raw:
        return False
    stride = target.width * 4
    offset = top * stride + left * 4
    if web is not None:
        end = offset + (height - 1) * stride + width * 4
        with memoryview(output)[offset:end] as part, memoryview(raw) as source_view:
            return web.run("nearest", part, source_view, (stride, width, height, operation, opacity),
                           columns=memoryview(columns).cast("B"), rows=memoryview(rows).cast("B"))[0]
    dest_pointer, source_pointer = _pointer(output, offset), _pointer(raw, 0)
    column_pointer, row_pointer = _pointer(columns, 0), _pointer(rows, 0)
    if operation and _parallel_ready(width, height):
        half = height // 2
        upper = (dest_pointer, stride, source_pointer, column_pointer, row_pointer, width, half, operation, opacity)
        lower = (_pointer(output, offset + half * stride), stride, source_pointer, column_pointer,
                 _pointer(rows, half * ctypes.sizeof(ctypes.c_size_t)), width, height - half, operation, opacity)
        if _run_parallel(api.nearest, upper, lower) is not None:
            return True
    api.nearest(dest_pointer, stride, source_pointer, column_pointer, row_pointer, width, height, operation, opacity)
    return True


def bilinear(target, source, raw, src, dest, clip, operation, opacity):
    if (sys.implementation.name != "cpython" or type(operation) is not int or operation not in (0, 2)
            or type(opacity) is not int or not 0 <= opacity <= 255
            or any(type(value) is not int or not -0x80000000 <= value <= 0x7fffffff
                   for value in (*src, *dest, *clip))):
        return False
    sx, sy, sw, sh = src
    dx, dy, dw, dh = dest
    left, top, right, bottom = clip
    if (min(sw, sh, dw, dh) <= 0 or not (max(dx, 0) <= left < right <= min(dx + dw, target.width))
            or not (max(dy, 0) <= top < bottom <= min(dy + dh, target.height))):
        return False

    # The Python loop skips pixels whose nearest coordinate falls outside the bitmap,
    # even though the four bilinear taps themselves use clamped coordinates.
    left = max(left, dx - sx * dw // sw)
    top = max(top, dy - sy * dh // sh)
    right = min(right, dx - (sx - source.width) * dw // sw)
    bottom = min(bottom, dy - (sy - source.height) * dh // sh)
    width, height = right - left, bottom - top
    if min(width, height) <= 0 or width * height < _MIN_PIXELS:
        return False
    web = _web_kernels()
    if web is None:
        kernel = getattr(_native_library(), "bilinear", None)
        if kernel is None:
            return False
    elif width * height < web.MIN_PIXELS:
        return False

    output = target.data
    if (type(output) is not bytearray or type(raw) not in (bytes, bytearray)
            or len(output) != target.width * target.height * 4 or len(raw) != source.width * source.height * 4):
        return False
    sample_x, sample_y = max(sx, 0), max(sy, 0)
    sample_width = min(sx + sw, source.width) - sample_x
    sample_height = min(sy + sh, source.height) - sample_y
    pitch, source_pitch = target.width * 4, source.width * 4
    offset, source_offset = top * pitch + left * 4, sample_y * source_pitch + sample_x * 4
    # A clipped span includes its row pitch and only the needed part of its last row.
    target_span = (height - 1) * pitch + width * 4
    source_span = (sample_height - 1) * source_pitch + sample_width * 4
    if web is not None and target_span + source_span > web.MAX_BYTES:
        return False

    target.independ("data")
    output = target.data
    if output is raw:
        return False
    options = (width, height, sample_width, sample_height, sx, sy, sw, sh, left - dx, top - dy, dw, dh,
               operation, opacity, int(sys.version_info >= (3, 12)))
    if web is not None:
        with (memoryview(output)[offset:offset + target_span] as part,
              memoryview(raw)[source_offset:source_offset + source_span] as source_view):
            return web.run("bilinear", part, source_view, (pitch, source_pitch, *options))[0]
    kernel(_pointer(output, offset), pitch, _pointer(raw, source_offset), source_pitch, *options)
    return True


def weighted_resample(target, source, raw, src, dest, bounds, sampling, operation, opacity):
    if (type(sampling) is not int or sampling not in (2, 4, 14, 15)
            or type(operation) is not int or operation not in (0, 2)
            or type(opacity) is not int or not 0 <= opacity <= 255):
        return False
    # CPython 3.12–3.14 use compensated sum for normalization of the triangular
    # weights. Area weights are integers and do not use that normalization.
    area = sampling in (14, 15)
    compensated = sys.implementation.name == "cpython" and sys.version_info[:2] in ((3, 12), (3, 13), (3, 14))
    if not area and not compensated:
        return False
    if any(type(value) is not int or not -0x80000000 <= value <= 0x7fffffff
           for value in (*src, *dest, *bounds)):
        return False
    sx, sy, sw, sh = src
    dx, dy, dw, dh = dest
    left, top, right, bottom = bounds
    width, height = right - left, bottom - top
    if (min(width, height, sw, sh) <= 0 or width * height < _MIN_PIXELS
            or not 0 <= sx <= source.width - sw or not 0 <= sy <= source.height - sh
            or not 0 <= left - dx <= dw - width or not 0 <= top - dy <= dh - height
            or not 0 <= left < right <= target.width or not 0 <= top < bottom <= target.height):
        return False
    web = _web_kernels()
    if web is None:
        kernel = getattr(_native_library(), "weighted_resample", None)
        if kernel is None:
            return False
    elif width * height < web.MIN_PIXELS:
        return False

    output = target.data
    pitch, source_pitch = target.width * 4, source.width * 4
    offset, source_offset = top * pitch + left * 4, sy * source_pitch + sx * 4
    if (type(output) is not bytearray or type(raw) not in (bytes, bytearray) or output is raw
            or not _fits_rectangle(output, pitch, offset, width, height)
            or not _fits_rectangle(raw, source_pitch, source_offset, sw, sh)):
        return False
    target_span = (height - 1) * pitch + width * 4
    source_span = (sh - 1) * source_pitch + sw * 4
    options = (width, height, sx, sy, sw, sh, left - dx, top - dy, dw, dh,
               14 if area else 2, int(compensated), operation, opacity)
    budget = _WEIGHTED_WORK_BYTES
    if web is not None:
        budget = min(budget, web.MAX_BYTES - target_span - source_span)
        if budget <= 0:
            return False
        with (memoryview(output)[offset:offset + target_span] as part,
              memoryview(raw)[source_offset:source_offset + source_span] as source_view):
            return web.run("weighted_resample", part, source_view, (pitch, source_pitch, *options, budget))[0]
    return bool(kernel(_pointer(output, offset), pitch, _pointer(raw, source_offset), source_pitch, *options, budget))


def _weighted_axis(taps, start, outputs, limit):
    offsets = array("I", [0])
    indices = array("I")
    weights = array("d")
    # The final table pads the integer prefix to align the float64 weights.
    header = (outputs + 2) // 2 * 8
    if header > limit:
        return None
    for line in taps:
        count = len(indices) + len(line)
        if (outputs + 2 + count) // 2 * 8 + count * 8 > limit:
            return None
        for position, weight in line:
            indices.append(position - start)
            weights.append(weight)
        offsets.append(count)
    if len(offsets) != outputs + 1:
        return None
    return bytearray().join((offsets, indices, bytes(4 * ((outputs + 1 + len(indices)) & 1)), weights))


def weighted(target, source, raw, bounds, samples, horizontal, vertical, divisors, operation, opacity):
    left, top, right, bottom = bounds
    width, height = right - left, bottom - top
    sample_x, sample_y, sample_width, sample_height = samples
    if (sys.byteorder != "little" or min(width, height, sample_width, sample_height) <= 0
            or width * height < _MIN_PIXELS or type(operation) is not int or operation not in (0, 2)
            or type(opacity) is not int or not 0 <= opacity <= 255
            or any(type(divisor) is not int or not 0 < divisor <= 0x7fffffff for divisor in divisors)):
        return False
    web = _web_kernels()
    if web is None:
        kernel = getattr(_native_library(), "weighted", None)
        if kernel is None:
            return False
    elif width * height < web.MIN_PIXELS:
        return False

    output = target.data
    pitch, source_pitch = target.width * 4, source.width * 4
    offset, source_offset = top * pitch + left * 4, sample_y * source_pitch + sample_x * 4
    if (type(output) is not bytearray or type(raw) not in (bytes, bytearray) or output is raw
            or not _fits_rectangle(output, pitch, offset, width, height)
            or not _fits_rectangle(raw, source_pitch, source_offset, sample_width, sample_height)):
        return False
    target_span = (height - 1) * pitch + width * 4
    source_span = (sample_height - 1) * source_pitch + sample_width * 4
    scratch = sample_width * 4
    budget = _WEIGHTED_WORK_BYTES - scratch
    if web is not None:
        budget = min(budget, web.MAX_BYTES - target_span - source_span - scratch)
    try:
        columns = _weighted_axis(horizontal, sample_x, width, budget)
        if columns is None:
            return False
        rows = _weighted_axis(vertical, sample_y, height, budget - len(columns))
        if rows is None:
            return False
    except (MemoryError, OverflowError):
        return False

    shape = (width, height, sample_width, sample_height)
    options = (*divisors, operation, opacity)
    if web is not None:
        with (memoryview(output)[offset:offset + target_span] as part,
              memoryview(raw)[source_offset:source_offset + source_span] as source_view):
            return web.run("weighted", part, source_view, (pitch, source_pitch, *shape, *options),
                           columns=columns, rows=rows)[0]
    return bool(kernel(_pointer(output, offset), pitch, _pointer(raw, source_offset), source_pitch, *shape,
                       _pointer(columns, 0), len(columns), _pointer(rows, 0), len(rows), *options))


def mask(target, target_stride, target_offset, source, source_stride, source_offset,
         width, height, step, operation):
    if (min(width, height) <= 0 or width * height < _MIN_PIXELS
            or type(step) is not int or step not in (1, 4)
            or type(operation) is not int or operation not in (0, 1, 2)
            or target is source or type(target) is not bytearray or type(source) not in (bytes, bytearray)
            or not _fits_rectangle(target, target_stride, target_offset, width, height)):
        return False
    row_bytes = (width - 1) * step + 1
    if not _fits_rows(source, source_stride, source_offset, row_bytes, height):
        return False
    web = _web_kernels()
    if web is not None:
        # A channel replacement is already a bulk byte copy on Python's side.
        if operation == 0 or width * height < web.MIN_PIXELS:
            return False
        target_end = target_offset + (height - 1) * target_stride + width * 4
        source_end = source_offset + (height - 1) * source_stride + row_bytes
        with memoryview(target)[target_offset:target_end] as out, memoryview(source)[source_offset:source_end] as src:
            return web.run("mask", out, src, (target_stride, source_stride, width, height, step, operation))[0]
    kernel = getattr(_native_library(), "mask", None)
    if kernel is None:
        return False
    dest, raw = _pointer(target, target_offset), _pointer(source, source_offset)
    if _parallel_ready(width, height):
        rows = height // 2
        above = (dest, target_stride, raw, source_stride, width, rows, step, operation)
        below = (_pointer(target, target_offset + rows * target_stride), target_stride,
                 _pointer(source, source_offset + rows * source_stride), source_stride,
                 width, height - rows, step, operation)
        if _run_parallel(kernel, above, below) is not None:
            return True
    kernel(dest, target_stride, raw, source_stride, width, height, step, operation)
    return True


def glyph_paint(target, target_stride, target_offset, source, source_stride, source_offset,
                width, height, color, opacity, face, hold_alpha, levels):
    if (min(width, height) <= 0 or width * height < _MIN_PIXELS
            or type(opacity) is not int or not -255 <= opacity <= 255 or opacity == 0
            or type(color) is not int or type(face) is not int or face not in (0, 1, 4)
            or (levels is not None and (type(levels) is not int or levels not in (65, 256)))
            or target is source or type(target) is not bytearray or type(source) not in (bytes, bytearray)
            or target_stride % 4 or target_offset % 4
            or not _fits_rectangle(target, target_stride, target_offset, width, height)
            or not _fits_rows(source, source_stride, source_offset, width, height)):
        return False
    web = _web_kernels()
    if web is not None:
        if width * height < web.MIN_PIXELS:
            return False
        kernel = None
    else:
        kernel = getattr(_native_library(), "glyph_paint", None)
        if kernel is None:
            return False
    table = None
    if levels and face == 0 and opacity > 0:
        from .layer_pixels import _glyph_weight_bytes

        table = _glyph_weight_bytes(levels)
    options = (width, height, (target_offset // 4) & 3, color & 0xffffffff, opacity, face, int(bool(hold_alpha)), levels or 0)
    if web is not None:
        end = target_offset + (height - 1) * target_stride + width * 4
        source_end = source_offset + (height - 1) * source_stride + width
        with memoryview(target)[target_offset:end] as part, memoryview(source)[source_offset:source_end] as mask:
            return web.run("glyph_paint", part, mask, (target_stride, source_stride, *options), lookup=table)[0]
    kernel(_pointer(target, target_offset), target_stride, _pointer(source, source_offset), source_stride,
           *options, _pointer(table, 0) if table is not None else None)
    return True


def glyph_shadow(target, source, width, height, radius, level, maximum):
    if (target is source or type(target) is not bytearray or type(source) not in (bytes, bytearray)
            or min(width, height) <= 0 or len(source) != width * height
            or type(radius) is not int or not 1 <= radius < 128
            or type(level) is not int or not -(1 << 31) <= level < (1 << 31)
            or type(maximum) is not int or maximum not in (64, 255)
            or len(target) != (width + 2 * radius) * (height + 2 * radius)):
        return False
    work = width * height * (radius * 2 + 1) ** 2
    if work < _MIN_PIXELS:
        return False
    web = _web_kernels()
    options = (width, height, radius, level, maximum)
    if web is not None:
        return work >= web.MIN_PIXELS and web.run("glyph_shadow", target, source, options)[0]
    kernel = getattr(_native_library(), "glyph_shadow", None)
    if kernel is None:
        return False
    kernel(_pointer(target, 0), _pointer(source, 0), *options)
    return True


def box_blur(target, source, width, height, bounds, radius_x, radius_y, alpha_weighted, use_fixed_point,
             *, workspace=None):
    left, top, right, bottom = bounds
    if (right - left) * (bottom - top) < _MIN_PIXELS:
        return False
    if (target is source or type(target) is not bytearray or type(source) not in (bytes, bytearray)
            or len(target) != len(source) or len(target) != width * height * 4
            or type(radius_x) is not int or type(radius_y) is not int or type(alpha_weighted) is not bool):
        return False
    options = (radius_x, radius_y, alpha_weighted, use_fixed_point)
    web = _web_kernels()
    if web is not None:
        if (right - left) * (bottom - top) < web.MIN_PIXELS:
            return False
        return web.run("box_blur", target, source, (width, height, *bounds, *options))[0]
    api = _native_library()
    if api is None:
        return False
    dest_pointer, source_pointer = _pointer(target, 0), _pointer(source, 0)
    common = (dest_pointer, source_pointer, width, height)
    reusable = getattr(api, "box_blur_workspace", None) if workspace is not None else None
    primary = workspace.blur_columns("blur-primary", width) if reusable is not None else None
    # Each worker reads the full source window, including rows across the split.
    # Very tall windows repeat too much setup if split into two blocks.
    if radius_y * 4 <= bottom - top and _parallel_ready(right - left, bottom - top):
        middle = (top + bottom) // 2
        upper = (*common, left, top, right, middle, *options)
        lower = (*common, left, middle, right, bottom, *options)
        secondary = workspace.blur_columns("blur-secondary", width) if primary is not None else None
        if secondary is not None:
            results = _run_parallel(reusable, (*upper, _pointer(primary, 0), width),
                                    (*lower, _pointer(secondary, 0), width))
        else:
            results = _run_parallel(api.box_blur, upper, lower)
        if results is not None:
            return all(results)
    if primary is not None:
        return bool(reusable(*common, *bounds, *options, _pointer(primary, 0), width))
    return bool(api.box_blur(*common, *bounds, *options))


def _color_rectangle(name, target, stride, offset, width, height, tables=None, options=()):
    if (min(width, height) <= 0 or width * height < _MIN_PIXELS or type(target) is not bytearray
            or not _fits_rectangle(target, stride, offset, width, height)):
        return False
    web = _web_kernels()
    if web is not None:
        if width * height < web.MIN_PIXELS:
            return False
        end = offset + (height - 1) * stride + width * 4
        with memoryview(target)[offset:end] as output:
            return web.run(name, output, tables, (stride, width, height, *options))[0]
    api = _native_library()
    kernel = getattr(api, name, None)
    if kernel is None:
        return False
    if tables is not None:
        options = (_pointer(tables, 0), *options)
    dest = _pointer(target, offset)
    if _parallel_ready(width, height):
        rows = height // 2
        upper = (dest, stride, width, rows, *options)
        lower = (_pointer(target, offset + rows * stride), stride, width, height - rows, *options)
        if _run_parallel(kernel, upper, lower) is not None:
            return True
    kernel(dest, stride, width, height, *options)
    return True


def grayscale(target, stride, offset, width, height):
    return _color_rectangle("grayscale", target, stride, offset, width, height)


def convert_alpha(target, stride, offset, width, height, additive):
    if type(additive) is not bool:
        return False
    return _color_rectangle("convert_alpha", target, stride, offset, width, height, options=(additive,))


def straight_alpha_for_blit(target, width, height):
    return _color_rectangle("straight_alpha_for_blit", target, width * 4, 0, width, height)


def flip_horizontal(target, stride, offset, width, height):
    if width < 2:
        return False
    return _color_rectangle("flip_horizontal", target, stride, offset, width, height)


def nine_patch(target, source, raw, src, dest, *, center):
    if sys.implementation.name != "cpython":
        return False
    sx, sy, sw, sh = src
    dx, dy, dw, dh = dest
    output = target.data
    if (dw * dh < _MIN_PIXELS or type(output) is not bytearray or type(raw) not in (bytes, bytearray)
            or output is raw or min(sx, sy, sw, sh, dw, dh) < 1
            or min(dx, dy) < 0 or dx + dw > target.width or dy + dh > target.height):
        return False
    sample_width = sw + int(not center)
    if (sx + sample_width > source.width or sy + sh > source.height
            or (not center and (sw == 1 or sh not in (1, dh)))):
        return False
    stride, source_stride = target.width * 4, source.width * 4
    target_offset, source_offset = dy * stride + dx * 4, sy * source_stride + sx * 4
    if (not _fits_rectangle(output, stride, target_offset, dw, dh)
            or not _fits_rectangle(raw, source_stride, source_offset, sample_width, sh)):
        return False
    options = (dw, dh, sx, sy, sw, sh, int(center), int(sys.version_info >= (3, 12)))
    web = _web_kernels()
    if web is not None:
        if dw * dh < web.MIN_PIXELS:
            return False
        dest_end = target_offset + (dh - 1) * stride + dw * 4
        source_end = source_offset + (sh - 1) * source_stride + sample_width * 4
        with memoryview(output)[target_offset:dest_end] as out, memoryview(raw)[source_offset:source_end] as src_data:
            return web.run("nine_patch", out, src_data, (stride, source_stride, *options))[0]
    kernel = getattr(_native_library(), "nine_patch", None)
    if kernel is None:
        return False
    kernel(_pointer(output, target_offset), stride, _pointer(raw, source_offset), source_stride, *options)
    return True


def color_key(target, rgb):
    if (type(target) is not bytearray or len(target) % 4 or len(target) // 4 < _MIN_PIXELS
            or type(rgb) is not int or not 0 <= rgb <= 0xffffff):
        return False
    count = len(target) // 4
    web = _web_kernels()
    if web is not None:
        return count >= web.MIN_PIXELS and web.run("color_key", target, None, (count, rgb))[0]
    kernel = getattr(_native_library(), "color_key", None)
    if kernel is None:
        return False
    kernel(_pointer(target, 0), count, rgb)
    return True


def _flat_image(name, target, source, start, length, pixels, args, scratch=0):
    web = _web_kernels()
    if web is not None:
        if pixels < web.MIN_PIXELS or len(target) + length + scratch > web.MAX_BYTES:
            return False
        with memoryview(source)[start:start + length] as part:
            return web.run(name, target, part, args)[0]
    kernel = getattr(_native_library(), name, None)
    return bool(kernel(_pointer(target, 0), _pointer(source, start), *args)) if kernel is not None else False


def alpha_box_u8(source, width, height, radius):
    count = width * height
    if (type(source) not in (bytes, bytearray) or len(source) != count
            or type(radius) is not int or radius <= 0 or not 0 < width <= 262144
            or height <= 0 or not 256 <= count <= _FLAT_IMAGE_LIMIT):
        return None
    radius = min(radius, max(width, height) - 1)
    web = _web_kernels()
    if web is not None:
        if count < web.MIN_PIXELS or count * 2 + width * 4 > web.MAX_BYTES:
            return None
        target = bytearray(count)
        return target if web.run("alpha_box_u8", target, source, (width, height, radius))[0] else None
    kernel = getattr(_native_library(), "alpha_box_u8", None)
    if kernel is None:
        return None
    target = bytearray(count)
    return target if kernel(_pointer(target, 0), _pointer(source, 0), width, height, radius) else None


def png_unfilter(target, source, start, width, height, channels, depth, scale):
    count = width * height
    if (width <= 0 or height <= 0 or not 1 <= channels <= 4
            or not 1024 <= count * channels <= _FLAT_IMAGE_LIMIT
            or (depth != 8 and (channels != 1 or depth not in (1, 2, 4)))
            or scale not in (1, 255 // ((1 << depth) - 1))
            or type(target) is not bytearray or len(target) != count * channels
            or type(source) is not bytes):
        return False
    row = (width * channels * depth + 7) // 8
    length = (row + 1) * height
    if not 0 <= start <= len(source) - length:
        return False
    return _flat_image("png_unfilter", target, source, start, length, count,
                       (width, height, channels, depth, scale), 0 if depth == 8 else 2 * row)


def bmp_dither(target, source, width, height, stride):
    count = width * height
    if (width <= 0 or height <= 0 or not 256 <= count <= _FLAT_IMAGE_LIMIT
            or type(source) not in (bytes, bytearray) or len(source) != count * 4
            or type(target) is not bytearray or len(target) != stride * height
            or stride != ((width + 3) & ~3)):
        return False
    return _flat_image("bmp_dither", target, source, 0, len(source), count, (width, height, stride))


def diff_rgba(target, reference, width, height, bounds, same, changed):
    count = width * height
    paint = same is not None or changed is not None
    if (not 0 < count <= 16_777_216 or count < _MIN_PIXELS or min(width, height) <= 0
            or len(target) != count * 4 or len(reference) != count * 4
            or type(target) not in ((bytearray,) if paint else (bytes, bytearray))
            or type(reference) not in (bytes, bytearray)):
        return False, None
    mode = 2 | (4 if same is not None else 0) | (8 if changed is not None else 0) if paint else int(bounds)
    same_word = 0 if same is None else int.from_bytes(same, "little")
    changed_word = 0 if changed is None else int.from_bytes(changed, "little")
    args = width, height, mode, same_word, changed_word
    web = _web_kernels()
    if web is not None:
        if count < web.MIN_PIXELS:
            return False, None
        success, reply = web.run("diff_rgba", target, reference, args, write_back=paint)
        if not success:
            return False, None
        return True, reply if bounds else reply[0]
    kernel = getattr(_native_library(), "diff_rgba", None)
    if kernel is None:
        return False, None
    result = (ctypes.c_uint32 * 4)() if bounds else None
    count = kernel(_pointer(target, 0), _pointer(reference, 0), *args, result)
    return True, (tuple(result) if count else None) if bounds else count


def fast_shrink(target, source, sw, sh, dw, dh, step_x, step_y):
    pixels = sw * sh
    if (min(sw, sh, dw, dh, step_x, step_y) <= 0 or not _MIN_PIXELS <= pixels <= 16_777_216
            or type(target) is not bytearray or type(source) not in (bytes, bytearray) or target is source
            or len(target) != dw * dh * 4 or len(source) != pixels * 4):
        return False
    step_x, step_y = min(step_x, sw), min(step_y, sh)
    if dw != (sw + step_x - 1) // step_x or dh != (sh + step_y - 1) // step_y:
        return False
    args = sw, sh, dw, dh, step_x, step_y
    web = _web_kernels()
    if web is not None:
        return pixels >= web.MIN_PIXELS and web.run("fast_shrink", target, source, args)[0]
    kernel = getattr(_native_library(), "fast_shrink", None)
    if kernel is None:
        return False
    kernel(_pointer(target, 0), _pointer(source, 0), *args)
    return True


def modulate_rgba(target, hue, saturation, lightness):
    if (type(target) is not bytearray or len(target) % 4 or not _MIN_PIXELS <= len(target) // 4 <= 16_777_216
            or not (-8.0 <= hue <= 8.0 and -1.0 <= saturation <= 1.0 and -1.0 <= lightness <= 1.0)):
        return False
    count = len(target) // 4
    args = count, hue, saturation, lightness
    web = _web_kernels()
    if web is not None:
        return count >= web.MIN_PIXELS and web.run("modulate_rgba", target, None, args)[0]
    kernel = getattr(_native_library(), "modulate_rgba", None)
    return bool(kernel(_pointer(target, 0), *args)) if kernel is not None else False


def gamma(target, stride, offset, width, height, tables, additive):
    if type(tables) is not bytes or len(tables) != 3 * 256 or type(additive) is not bool:
        return False
    return _color_rectangle("gamma", target, stride, offset, width, height, tables, (additive,))


def lightness_rgb(target, stride, offset, width, height, palette, weight):
    if type(palette) is not bytes or len(palette) != 768 or type(weight) is not int or not 0 <= weight <= 256:
        return False
    return _color_rectangle("lightness_rgb", target, stride, offset, width, height, palette, (weight,))


def fill(target, stride, offset, width, height, color, face, opacity):
    if type(color) is not int or type(face) is not int or face not in (0, 1, 4):
        return False
    if type(opacity) is not int or (face == 4 and opacity < 0):
        return False
    options = (color & 0xffffffff, face, max(-255, min(255, opacity)))
    return _color_rectangle("fill", target, stride, offset, width, height, options=options)


def affine(target, target_size, source, source_size, src, matrix, bounds, sample_bounds, det, *,
           linear, hold_alpha, operation, opacity, face, bitmap_blend, draw, report_bounds):
    left, top, right, bottom = bounds
    if not all(type(value) is int for value in (*target_size, *source_size, *src, *bounds, *sample_bounds)):
        return False, None
    width, height = target_size
    source_width, source_height = source_size
    sx, sy, sw, sh = src
    sample_left, sample_top, sample_right, sample_bottom = sample_bounds
    if (not (0 <= left < right <= width and 0 <= top < bottom <= height)
            or (right - left) * (bottom - top) < _MIN_PIXELS
            or not (0 <= sx < sx + sw <= source_width and 0 <= sy < sy + sh <= source_height)
            or not (0 <= sample_left < sample_right <= source_width and 0 <= sample_top < sample_bottom <= source_height)):
        return False, None
    # Keep integral intermediate products exact when C evaluates them as doubles.
    if not all(type(value) is float or (type(value) is int and abs(value) <= 2**23) for value in matrix):
        return False, None
    if not all(type(flag) is bool for flag in (linear, hold_alpha, draw, report_bounds)):
        return False, None
    if draw and operation is not None and (
            type(operation) is not int or operation not in (1, 2, 3, 4, 5, 8, 9, 10, 11, 12)
            or type(opacity) is not int or not 0 <= opacity <= 255 or type(face) is not int or face not in range(5)):
        return False, None
    if draw and (type(target) is not bytearray or type(source) not in (bytes, bytearray) or target is source
                 or len(target) != width * height * 4 or len(source) != source_width * source_height * 4):
        return False, None
    flags = linear | (hold_alpha << 1) | (bitmap_blend << 2) | (draw << 3)
    mode, opacity, face = (operation, opacity, face) if draw and operation is not None else (0, 0, 0)
    web = _web_kernels()
    if web is not None:
        if (right - left) * (bottom - top) < web.MIN_PIXELS:
            return False, None
        return web.run("affine", target if draw else None, source if draw else None,
                       (width, source_width, src, matrix, bounds, sample_bounds, det,
                        flags, mode, opacity, face, report_bounds))
    api = _native_library()
    kernel = getattr(api, "affine", None)
    if kernel is None:
        return False, None

    rect = ctypes.c_size_t * 4
    coeffs = (ctypes.c_double * 6)(*matrix)
    changed = rect() if report_bounds else None
    target_pointer = _pointer(target, 0) if draw else None
    source_pointer = _pointer(source, 0) if draw else None
    kernel(target_pointer, width, source_pointer, source_width, rect(*src), coeffs, rect(*bounds),
           rect(*sample_bounds), det, flags, mode, opacity, face, changed)
    return True, tuple(changed) if changed is not None and changed[2] else None
