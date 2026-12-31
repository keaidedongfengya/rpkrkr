"""Packed RGBA operations exposed through PluginContext.pixels."""

from contextlib import contextmanager
from math import isfinite
from threading import get_ident

from ..tjs import layer_pixels_native
from ..tjs.interp import TjsRuntimeError
from ..tjs.layer_pixels import (
    BLEND_MODES, LayerPixels, apply_alpha_mask, blend_layer_pixel, box_blur_radii, clear_rgb_key,
    gamma_tables, rgba_differences,
)
from ..tjs.pixel_workspace import DEFAULT_BYTES, PixelWorkspace


_BLIT_SAMPLING = {"nearest": 0, "bilinear": 0, "bicubic": 3, "lanczos3": 8, "area": 14}


def _plane(data, width, height, label):
    if type(width) is not int or type(height) is not int:
        raise TypeError(f"{label} width and height must be integers")
    try:
        plane = LayerPixels.deferred(width, height)
    except TjsRuntimeError as exc:
        raise ValueError(f"Invalid {label.lower()} image size") from exc
    if len(data) != width * height * 4:
        raise ValueError(f"{label} RGBA length must be width × height × 4")
    plane.data = data
    return plane


@contextmanager
def _target_plane(target, width, height):
    if type(target) is not bytearray:
        raise TypeError("Target pixels must be a bytearray")
    # Keep the bytearray's size fixed from validation until the operation returns.
    with memoryview(target):
        yield _plane(target, width, height, "Target")


@contextmanager
def _planes(target, width, height, source, source_width, source_height, workspace=None):
    if type(source) not in (bytes, bytearray):
        raise TypeError("Source pixels must be bytes or a bytearray")
    with _target_plane(target, width, height) as output, memoryview(source):
        input_plane = _plane(source, source_width, source_height, "Source")
        if source is target:
            input_plane.data = workspace.snapshot(source) if workspace is not None else bytes(source)
        yield output, input_plane


def _rectangle(rect, label):
    if type(rect) not in (tuple, list) or len(rect) != 4 or any(type(value) is not int for value in rect):
        raise TypeError(f"{label} must contain four integers (x, y, width, height)")
    x, y, width, height = rect
    if width < 0 or height < 0:
        raise ValueError(f"{label} width and height must be nonnegative")
    return x, y, width, height


def _source_rect(rect, source):
    x, y, width, height = _rectangle(rect, "Source rectangle")
    if x < 0 or y < 0 or x + width > source.width or y + height > source.height:
        raise ValueError("Source rectangle must be inside the source image")
    return x, y, width, height


def _clip_rect(clip):
    return None if clip is None else _rectangle(clip, "Clip rectangle")


def _position(value):
    if type(value) not in (tuple, list) or len(value) != 2 or any(type(part) is not int for part in value):
        raise TypeError("Mask position must contain two integers (x, y)")
    return tuple(value)


def _opacity(opacity):
    if type(opacity) is not int:
        raise TypeError("Opacity must be an integer")
    if not 0 <= opacity <= 255:
        raise ValueError("Opacity must be between 0 and 255")


def _affine_matrix(matrix):
    if (type(matrix) not in (tuple, list) or len(matrix) != 6
            or any(type(value) not in (int, float) for value in matrix)):
        raise TypeError("Affine matrix must contain six numbers (a, b, c, d, tx, ty)")
    try:
        coefficients = tuple(map(float, matrix))
    except OverflowError:
        raise ValueError("Affine coefficients must be finite") from None
    if not all(map(isfinite, coefficients)):
        raise ValueError("Affine coefficients must be finite")
    return coefficients


def _gamma_channels(channels):
    if type(channels) not in (tuple, list) or len(channels) != 3:
        raise TypeError("Gamma channels must contain three (gamma, low, high) triples in RGB order")
    checked = []
    for channel in channels:
        if type(channel) not in (tuple, list) or len(channel) != 3:
            raise TypeError("Each gamma channel must contain (gamma, low, high)")
        gamma, low, high = channel
        if type(gamma) not in (int, float) or type(low) is not int or type(high) is not int:
            raise TypeError("Gamma must be a number, and channel bounds must be integers")
        try:
            gamma = float(gamma)
        except OverflowError:
            raise ValueError("Gamma must be finite") from None
        if not isfinite(gamma):
            raise ValueError("Gamma must be finite")
        if not (-2**31 <= low < 2**31 and -2**31 <= high < 2**31):
            raise ValueError("Gamma channel bounds must be signed 32-bit integers")
        checked.append((gamma, low, high))
    return tuple(checked)


def _blur_options(radius_x, radius_y, alpha_weighted):
    if type(radius_x) is not int or type(radius_y) is not int:
        raise TypeError("Blur radii must be integers")
    if radius_x < 0 or radius_y < 0:
        raise ValueError("Blur radii must be nonnegative")
    if type(alpha_weighted) is not bool:
        raise TypeError("Alpha weighting must be a bool")
    return radius_x, radius_y, alpha_weighted


def _gamma_options(channels, additive):
    if type(additive) is not bool:
        raise TypeError("Additive alpha must be a bool")
    return _gamma_channels(channels), additive


class _PixelFilters:
    __slots__ = ("_operations", "_owner")

    def __init__(self):
        self._operations = []
        self._owner = get_ident()

    def _add(self, name, clip, *options):
        if self._owner != get_ident():
            raise RuntimeError("Pixel filter chain is closed or belongs to another thread")
        self._operations.append((name, _clip_rect(clip), options))

    def _close(self):
        operations, self._operations = self._operations, None
        self._owner = None
        return operations

    def grayscale(self, *, clip=None):
        self._add("grayscale", clip)

    def gamma(self, channels, *, additive=False, clip=None):
        self._add("gamma", clip, *_gamma_options(channels, additive))

    def box_blur(self, radius_x, radius_y, *, alpha_weighted=True, clip=None):
        self._add("box_blur", clip, *_blur_options(radius_x, radius_y, alpha_weighted))


def _web_filter_chain(output, operations):
    web = layer_pixels_native._web_kernels()
    if web is None or not 2 <= len(operations) <= 256:
        return False
    width, height = output.width, output.height
    size = len(output.data)
    if width * height < web.MIN_PIXELS or size > web.MAX_BYTES:
        return False
    active = []
    throughput = 0
    need_blur = False
    for name, clip, options in operations:
        left, top, right, bottom = bounds = output.bounds(clip)
        if left >= right or top >= bottom:
            continue
        if name == "box_blur":
            if not (options[0] or options[1]):
                continue
            need_blur = True
            throughput += size * 2
        else:
            if name == "gamma" and all(entry == (1, 0, 255) for entry in options[0]):
                continue
            throughput += ((bottom - top - 1) * width + right - left) * 4
        active.append((name, bounds, options))
    estimated = size + (size + width * 32 if need_blur else 0) + 768 * sum(
        name == "gamma" for name, _, _ in active)
    if len(active) < 2 or throughput < size or estimated > web.MAX_BYTES:
        return False
    transfers = bytearray()
    steps = []
    for name, bounds, options in active:
        if name == "gamma":
            channels, additive = options
            steps.append((name, *bounds, len(transfers), int(additive)))
            transfers.extend(b"".join(gamma_tables(channels)))
        elif name == "box_blur":
            rx, ry, weighted = options
            rx, ry, fixed = box_blur_radii(width, height, rx, ry)
            steps.append((name, *bounds, rx, ry, int(weighted), int(fixed)))
        else:
            steps.append((name, *bounds))
    return web.run("filter_chain", output.data, transfers, (width, height, steps))[0]


class PluginPixels:
    """Synchronous operations on caller-owned buffers, with no layer side effects."""

    __slots__ = ("_workspace",)

    def __init__(self, workspace=None):
        self._workspace = workspace

    def _active_workspace(self):
        if self._workspace is not None:
            self._workspace.check()
        return self._workspace

    def _target(self, target, width, height):
        self._active_workspace()
        return _target_plane(target, width, height)

    @contextmanager
    def workspace(self, *, max_bytes=DEFAULT_BYTES):
        """Use the same bounded temporary buffers for a sequence of operations."""
        self._active_workspace()
        scratch = PixelWorkspace(max_bytes)
        try:
            yield PluginPixels(scratch)
        finally:
            scratch.close()

    @contextmanager
    def filter_chain(self, target, width, height):
        """Queue independent in-place filters on one image and run them in order on exit."""
        with self._target(target, width, height) as output:
            filters = _PixelFilters()
            try:
                yield filters
            finally:
                operations = filters._close()
            if not operations or _web_filter_chain(output, operations):
                return
            work = self._workspace if self._workspace is not None else PixelWorkspace(DEFAULT_BYTES)
            try:
                for name, clip, options in operations:
                    if name == "grayscale":
                        output.grayscale(clip)
                    elif name == "gamma":
                        channels, additive = options
                        output.gamma(channels, clip, additive)
                    else:
                        rx, ry, weighted = options
                        output.box_blur(rx, ry, clip, weighted, workspace=work)
            finally:
                if self._workspace is None:
                    work.close()

    def affine_image_into(self, target, width, height, source, source_width, source_height, source_rect, matrix, *,
                          interpolation="bilinear", clip=None):
        """Copy RGBA through a KiriKiri affine transform within the optional clip."""
        if type(interpolation) is not str:
            raise TypeError("Affine interpolation must be a string")
        if interpolation not in ("nearest", "bilinear"):
            raise ValueError("Affine interpolation must be 'nearest' or 'bilinear'")
        coefficients = _affine_matrix(matrix)
        clip = _clip_rect(clip)
        with _planes(target, width, height, source, source_width, source_height,
                     self._active_workspace()) as (output, input_plane):
            rect = _source_rect(source_rect, input_plane)
            output.affine(input_plane, rect, coefficients, clip=clip, linear=interpolation == "bilinear")

    def photoshop_blend_into(self, target, source, width, height, mode, *, opacity=255):
        """Blend aligned RGBA images using KiriKiri's Photoshop layer modes."""
        if type(mode) not in (int, str):
            raise TypeError("Photoshop mode must be an integer or a string")
        if type(mode) is str:
            mode = BLEND_MODES.get(mode)
        if mode is None or not 13 <= mode <= 28:
            raise ValueError("Photoshop mode must be an omPs name or an integer from 13 to 28")
        _opacity(opacity)
        with _planes(target, width, height, source, width, height, self._active_workspace()) as (output, input_plane):
            rect = (0, 0, width, height)
            output.copy(input_plane, rect, rect, operation=mode, opacity=opacity, pixel_blend=blend_layer_pixel)

    def additive_alpha_over_into(self, target, source, width, height, *, opacity=255):
        """Composite straight RGBA over a KiriKiri additive-alpha RGBA plane."""
        _opacity(opacity)
        with _planes(target, width, height, source, width, height, self._active_workspace()) as (output, input_plane):
            rect = (0, 0, width, height)
            output.copy(input_plane, rect, rect, face=4, operation=2, opacity=opacity,
                        pixel_blend=blend_layer_pixel)

    def blit_into(self, target, width, height, source, source_width, source_height, source_rect, target_rect, *,
                  blend="copy", opacity=255, interpolation="nearest", clip=None):
        """Copy RGBA or composite straight alpha, optionally interpolating when scaled."""
        _opacity(opacity)
        if type(blend) is not str:
            raise TypeError("Blit blend must be a string")
        if blend not in ("copy", "alpha"):
            raise ValueError("Blit blend must be 'copy' or 'alpha'")
        if blend == "copy" and opacity != 255:
            raise ValueError("Blit opacity applies to 'alpha' blend")
        if type(interpolation) is not str:
            raise TypeError("Blit interpolation must be a string")
        if interpolation not in _BLIT_SAMPLING:
            raise ValueError("Unknown blit interpolation: " + interpolation)
        target_rect = _rectangle(target_rect, "Target rectangle")
        clip = _clip_rect(clip)
        with _planes(target, width, height, source, source_width, source_height,
                     self._active_workspace()) as (output, input_plane):
            rect = _source_rect(source_rect, input_plane)
            if (interpolation == "area" and min(*rect[2:], *target_rect[2:]) > 0
                    and (target_rect[2] > rect[2] or target_rect[3] > rect[3])):
                raise ValueError("Area interpolation can only reduce image dimensions")
            output.copy(input_plane, rect, target_rect, clip=clip, operation=2 if blend == "alpha" else None,
                        opacity=opacity, linear=interpolation == "bilinear", sampling=_BLIT_SAMPLING[interpolation],
                        sharpness=-1.0 if interpolation == "bicubic" else 0.0, area_source_origin=True)

    def fill_into(self, target, width, height, color, *, rect=None, blend="copy", clip=None):
        """Fill with a packed RGBA color or blend it using Layer.colorRect rules."""
        if (type(color) not in (tuple, list, bytes, bytearray) or len(color) != 4
                or any(type(channel) is not int for channel in color)):
            raise TypeError("Fill color must contain four integer channels in RGBA order")
        if any(not 0 <= channel <= 255 for channel in color):
            raise ValueError("Fill color channels must be between 0 and 255")
        if type(blend) is not str:
            raise TypeError("Fill blend must be a string")
        if blend not in ("copy", "alpha"):
            raise ValueError("Fill blend must be 'copy' or 'alpha'")
        rect = None if rect is None else _rectangle(rect, "Fill rectangle")
        clip = _clip_rect(clip)
        red, green, blue, alpha = color
        argb = alpha << 24 | red << 16 | green << 8 | blue
        with self._target(target, width, height) as output:
            output.fill(rect, argb, opacity=alpha if blend == "alpha" else None, clip=clip)

    def apply_mask_into(self, target, width, height, mask, mask_width, mask_height, mask_rect=None, position=(0, 0),
                        *, channel=None, mode="multiply", additive=False, clip=None):
        """Replace or multiply target alpha with an 8-bit plane or one RGBA channel."""
        if type(mask) not in (bytes, bytearray):
            raise TypeError("Mask pixels must be bytes or a bytearray")
        if channel is not None and type(channel) is not str:
            raise TypeError("Mask channel must be a string or None")
        if channel is not None and channel not in ("r", "g", "b", "a"):
            raise ValueError("Mask channel must be 'r', 'g', 'b', 'a' or None")
        if type(mode) is not str or type(additive) is not bool:
            raise TypeError("Mask mode must be a string and additive must be a bool")
        if mode not in ("replace", "multiply"):
            raise ValueError("Mask mode must be 'replace' or 'multiply'")
        if additive and mode != "multiply":
            raise ValueError("An additive-alpha mask must use multiply mode")
        dx, dy = _position(position)
        clip = _clip_rect(clip)
        if type(mask_width) is not int or type(mask_height) is not int:
            raise TypeError("Mask width and height must be integers")
        try:
            source = LayerPixels.deferred(mask_width, mask_height)
        except TjsRuntimeError as exc:
            raise ValueError("Invalid mask image size") from exc
        sx, sy, sw, sh = _source_rect(mask_rect if mask_rect is not None else (0, 0, mask_width, mask_height),
                                      source)
        step = 1 if channel is None else 4
        index = 0 if channel is None else "rgba".index(channel)
        with self._target(target, width, height) as output, memoryview(mask):
            if len(mask) != mask_width * mask_height * step:
                raise ValueError("Mask length does not match its dimensions and channel format")
            cx, cy, cr, cb = output.bounds(clip)
            left, top = max(cx, dx), max(cy, dy)
            right, bottom = min(cr, dx + sw), min(cb, dy + sh)
            if left >= right or top >= bottom:
                return
            if mask is target:
                workspace = self._workspace
                mask = workspace.snapshot(mask) if workspace is not None else bytes(mask)
            offset = ((sy + top - dy) * mask_width + sx + left - dx) * step + index
            operation = 0 if mode == "replace" else 2 if additive else 1
            apply_alpha_mask(target, width * 4, (top * width + left) * 4,
                             mask, mask_width * step, offset, right - left, bottom - top, step, operation)

    def box_blur_into(self, target, width, height, radius_x, radius_y, *, alpha_weighted=True, clip=None):
        """Blur a straight RGBA image using the clipped KiriKiri box filter."""
        _blur_options(radius_x, radius_y, alpha_weighted)
        clip = _clip_rect(clip)
        with self._target(target, width, height) as output:
            output.box_blur(radius_x, radius_y, clip, alpha_weighted, workspace=self._workspace)

    def convert_alpha_into(self, target, width, height, *, additive):
        """Convert between straight and additive alpha using Layer.convertType rules."""
        if type(additive) is not bool:
            raise TypeError("additive must be a bool")
        with self._target(target, width, height) as output:
            output.convert_alpha(additive=additive)

    def straight_rgba_for_blit(self, source, width, height):
        """Return RGBA for a renderer that multiplies RGB by alpha when blitting."""
        self._active_workspace()
        if type(source) not in (bytes, bytearray):
            raise TypeError("Source pixels must be bytes or a bytearray")
        with memoryview(source):
            return _plane(source, width, height, "Source").straight_alpha_rgba()

    def flip_into(self, target, width, height, *, horizontal, rect=None):
        """Mirror packed pixels inside the intersection of a rectangle and the image."""
        if type(horizontal) is not bool:
            raise TypeError("horizontal must be a bool")
        rect = _clip_rect(rect)
        with self._target(target, width, height) as output:
            output.flip(horizontal, rect)

    def copy_nine_patch_into(self, target, width, height, source, source_width, source_height):
        """Expand a marked image with Layer.copy9Patch rules and return its margins."""
        with _planes(target, width, height, source, source_width, source_height,
                     self._active_workspace()) as (output, input_plane):
            return output.copy_nine_patch(input_plane)

    def color_key_into(self, target, width, height, rgb):
        """Give exactly matching RGB pixels zero alpha. The key is packed 0xRRGGBB."""
        if type(rgb) is not int:
            raise TypeError("The color key must be an integer")
        if not 0 <= rgb <= 0xffffff:
            raise ValueError("The color key must be between 0 and 0xffffff")
        with self._target(target, width, height):
            clear_rgb_key(target, rgb)

    def diff_rgba(self, source, reference, width, height, *, bounds=False):
        """Return the visible difference count, or the smallest (x, y, w, h) enclosing them."""
        self._active_workspace()
        if type(bounds) is not bool:
            raise TypeError("Diff bounds must be a bool")
        if type(source) not in (bytes, bytearray) or type(reference) not in (bytes, bytearray):
            raise TypeError("Diff pixels must be bytes or bytearrays")
        with memoryview(source), memoryview(reference):
            _plane(source, width, height, "Source")
            _plane(reference, width, height, "Reference")
            return rgba_differences(source, reference, width, height, bounds=bounds)

    def paint_rgba_diff_into(self, target, reference, width, height, *, same=None, changed=None):
        """Paint optional RGBA byte colors and return the pre-paint visible difference count."""
        if any(color is not None and type(color) is not bytes for color in (same, changed)):
            raise TypeError("Diff paint colors must be bytes or None")
        if any(color is not None and len(color) != 4 for color in (same, changed)):
            raise ValueError("Diff paint colors must have four RGBA bytes")
        if type(reference) not in (bytes, bytearray):
            raise TypeError("Reference pixels must be bytes or a bytearray")
        with self._target(target, width, height), memoryview(reference):
            _plane(reference, width, height, "Reference")
            return rgba_differences(target, reference, width, height, same=same, changed=changed)

    def grayscale_into(self, target, width, height, *, clip=None):
        """Apply KiriKiri grayscale to RGB while preserving every alpha byte."""
        clip = _clip_rect(clip)
        with self._target(target, width, height) as output:
            output.grayscale(clip)

    def gamma_into(self, target, width, height, channels, *, additive=False, clip=None):
        """Apply per-channel gamma correction to straight or additive-alpha RGBA."""
        channels, additive = _gamma_options(channels, additive)
        clip = _clip_rect(clip)
        with self._target(target, width, height) as output:
            output.gamma(channels, clip, additive)

    def lightness_rgb_into(self, target, width, height, palette, *, weight=256, clip=None):
        """Map rounded min/max RGB lightness through a palette and mix it into RGB."""
        if type(palette) is not bytes:
            raise TypeError("The RGB palette must be bytes")
        if len(palette) != 768:
            raise ValueError("The RGB palette must contain 256 RGB triples")
        if type(weight) is not int:
            raise TypeError("Weight must be an integer")
        if not 0 <= weight <= 256:
            raise ValueError("Weight must be between 0 and 256")
        clip = _clip_rect(clip)
        with self._target(target, width, height) as output:
            left, top, right, bottom = output.bounds(clip)
            if left >= right or top >= bottom or not weight:
                return
            stride = width * 4
            if layer_pixels_native.lightness_rgb(target, stride, top * stride + left * 4,
                                                 right - left, bottom - top, palette, weight):
                return
            inverse = 256 - weight
            for y in range(top, bottom):
                for offset in range(y * stride + left * 4, y * stride + right * 4, 4):
                    r, g, b = target[offset], target[offset + 1], target[offset + 2]
                    entry = ((min(r, g, b) + max(r, g, b) + 1) >> 1) * 3
                    target[offset] = (palette[entry] * weight + r * inverse) >> 8
                    target[offset + 1] = (palette[entry + 1] * weight + g * inverse) >> 8
                    target[offset + 2] = (palette[entry + 2] * weight + b * inverse) >> 8
