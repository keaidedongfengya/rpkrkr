"""Complete the bitmap of a layer and its visible children."""

from functools import lru_cache

from . import layer_pixels_native
from .interp import NULL, to_int
from .layer_pixels import (
    LayerPixels,
    MAX_LAYER_PIXELS,
    _LAYER_BLEND,
    _PACKED_RGBA_BYTES,
    _extreme_lanes,
    _lerp_opaque_layer_row,
    _rgba_lane_masks,
    _saturate_lanes,
    blend_layer_pixel,
)


_RGB_MODES = (3, 4, 5, 8, 9, 10, 11)
_PS_MODES = range(13, 29)
PASSTHROUGH_TYPES = (0, 6, 7)
_FACES = {1: 1, 2: 0, 12: 4, **dict.fromkeys(_RGB_MODES, 1), **dict.fromkeys(_PS_MODES, 0)}


def has_special_blend(kind):
    return kind in _RGB_MODES or kind in _PS_MODES


def layer_child_alpha(layer):
    opacity = layer.get("opacity")
    if opacity is None:
        return 1.0
    if opacity <= 0:
        return 0.0
    if layer.get("type") in PASSTHROUGH_TYPES:
        return 1.0
    return min(1.0, opacity / 255.0)


def layer_parent_alpha(layer, layouts=None):
    alpha = 1.0
    seen = {id(layer)}
    parent = layer.get("parent")
    while parent not in (None, NULL) and id(parent) not in seen:
        seen.add(id(parent))
        layout = layouts.get(parent, parent) if layouts is not None else parent
        alpha *= layer_child_alpha(layout)
        if not alpha:
            break
        parent = parent.get("parent")
    return alpha


def complete_bitmap(layer, get_pixels, *, include_layer=None, layout_for=None, region=None):
    """Complete a layer-local rectangle of half-open edges, or the whole layer.

    A returned bitmap starts at the clipped rectangle's top-left. Large layout
    containers can have only a small visible portion, even when they own no image.
    """
    if layout_for is None:
        def layout_for(node):
            return node

    def draw_children(node, target, face, x, y, clip, phase):
        for child in getattr(node.get("children"), "items", ()):
            if child.invalid or (include_layer is not None and not include_layer(child)):
                continue
            layout = layout_for(child)
            opacity = to_int(layout.get("opacity"))
            if not layout.get("visible") or opacity <= 0:
                continue
            left = x + to_int(layout.get("left"))
            top = y + to_int(layout.get("top"))
            w, h = _size(layout)
            x0, y0 = max(clip[0], left), max(clip[1], top)
            x1, y1 = min(clip[2], left + w), min(clip[3], top + h)
            if x0 >= x1 or y0 >= y1:
                continue
            kind = to_int(layout.get("type"))
            if kind in PASSTHROUGH_TYPES:
                if not draw_children(child, target, face, left, top, (x0, y0, x1, y1), phase):
                    return False
                continue
            if kind == 12 and face == 0:
                continue  # KRKRZ's bmAddAlphaOnAlpha leaves the target pixels as-is.
            pixels = complete(child, (x0 - left, y0 - top, x1 - left, y1 - top))
            if pixels is None:
                return False
            dest = (x0, y0, x1 - x0, y1 - y0)
            src = (0, 0, pixels.width, pixels.height)
            bounds = (x0, y0, x1 - x0, y1 - y0)
            if kind == 1 and opacity == 255:
                target.copy(pixels, src, dest, clip=bounds)
            elif kind == 2 and face == 1 and 0 < opacity <= 255:
                _alpha_over_opaque(target, pixels, x0, y0, (x0, y0, x1, y1), opacity, phase=phase)
            elif kind in _RGB_MODES and (opacity <= 255 or kind in (3, 8)):
                _blend_rgb_rows(target, pixels, x0, y0, (x0, y0, x1, y1), kind, opacity)
            elif kind == 12:
                target.copy(pixels, src, dest, clip=bounds, face=face, operation=kind, opacity=opacity)
            else:
                target.copy(pixels, src, dest, clip=bounds, face=face, operation=kind, opacity=opacity,
                            hold_alpha=kind not in (1, 2) and face != 1,
                            pixel_blend=blend_layer_pixel)
        return True

    def complete(node, bounds):
        layout = layout_for(node)
        kind = to_int(layout.get("type"))
        width, height = _size(layout)
        x0, y0, x1, y1 = (0, 0, width, height) if bounds is None else bounds
        x0, y0, x1, y1 = max(0, x0), max(0, y0), min(width, x1), min(height, y1)
        w, h = x1 - x0, y1 - y0
        if kind not in _FACES or min(w, h) <= 0 or w * h > MAX_LAYER_PIXELS:
            return None
        source = get_pixels(node)
        if source is False:
            return None
        dx = to_int(layout.get("imageLeft")) - x0
        dy = to_int(layout.get("imageTop")) - y0
        if source is not None:
            source.sync_native()
        if source is not None and (source.width, source.height, dx, dy) == (w, h, 0, 0):
            frame = LayerPixels(w, h, source.data)
        else:
            frame = LayerPixels(w, h)
            if kind != 12:
                color = to_int(layout.get("neutralColor")) & 0xFFFFFF
                if kind == 1:
                    color |= 0xFF000000
                elif kind == 2:
                    color = 0x00FFFFFF
                frame.fill((0, 0, w, h), color)
            if source is not None:
                frame.copy(source, (0, 0, source.width, source.height), (dx, dy, source.width, source.height))
        if draw_children(node, frame, _FACES[kind], -x0, -y0, (0, 0, w, h), x0 & 3):
            if kind == 1:
                frame.data[3::4] = b"\xff" * (w * h)
            return frame
        return None

    return complete(layer, region)


def _size(layer):
    return to_int(layer.get("width")), to_int(layer.get("height"))


@lru_cache(maxsize=8)
def _rgb_blend_table(kind, opacity):
    blend = _LAYER_BLEND[kind]
    return tuple(bytes(blend(s, d, opacity) for d in range(256)) for s in range(256))


def _blend_rgb_rows(target, source, left, top, clip, kind, opacity):
    # These KRKR layer modes use RGB only and keep the destination alpha.
    x0, y0, x1, y1 = clip
    columns = x1 - x0
    target_stride, source_stride = target.width * 4, source.width * 4
    if layer_pixels_native.rgb(
            target.data, target_stride, y0 * target_stride + x0 * 4,
            source.data, source_stride, (y0 - top) * source_stride + (x0 - left) * 4,
            columns, y1 - y0, kind, opacity, composite=True):
        return
    length = columns * 4
    src, dst = source.data, target.data
    extrema = kind in (9, 10) and opacity == 255
    if kind == 3 or extrema:
        lanes, low_bits, rgb = _rgba_lane_masks(columns)
        guards = low_bits << 8
        scale = bytes(v * opacity >> 8 for v in range(256)) if opacity != 255 else None
    else:
        tables = _rgb_blend_table(kind, opacity)
        # Only skip a channel when this mode leaves every destination value intact.
        neutral = 0 if kind in (8, 10) else 255 if kind in (4, 9) else None
    for y in range(y0, y1):
        begin = ((y - top) * source.width + x0 - left) * 4
        start = (y * target.width + x0) * 4
        end = start + length
        if extrema:
            over = int.from_bytes(src[begin:begin + length], "little")
            under = int.from_bytes(dst[start:end], "little")
            even = _extreme_lanes(over & lanes, under & lanes, guards, low_bits, kind == 10)
            odd = _extreme_lanes((over >> 8) & lanes, (under >> 8) & lanes, guards, low_bits, kind == 10)
            dst[start:end] = ((under & ~rgb) | ((even | (odd << 8)) & rgb)).to_bytes(length, "little")
        elif kind == 3:
            row = src[begin:begin + length]
            if scale is not None:
                row = row.translate(scale)
            contribution = int.from_bytes(row, "little") & rgb
            if contribution:
                under = int.from_bytes(dst[start:end], "little")
                # Add alternating bytes in separate 16-bit lanes so the carry
                # used for saturation cannot reach a neighboring color channel.
                even = (under & lanes) + (contribution & lanes)
                odd = ((under >> 8) & lanes) + ((contribution >> 8) & lanes)
                summed = _saturate_lanes(even, lanes, low_bits) | (_saturate_lanes(odd, lanes, low_bits) << 8)
                dst[start:end] = summed.to_bytes(length, "little")
        else:
            for channel in range(3):
                colors = src[begin + channel:begin + length:4]
                if neutral is None or colors.count(neutral) != columns:
                    dst[start + channel:end:4] = bytes(
                        tables[s][d] for s, d in zip(colors, dst[start + channel:end:4]))


@lru_cache(maxsize=32)
def _layer_alpha_scale(opacity):
    return bytes(alpha * opacity >> 8 for alpha in range(256))


def _alpha_over_opaque(target, source, left, top, clip, opacity=255, *, phase=0):
    """Apply the original opaque-target copy rule for mixed groups of four."""
    x0, y0, x1, y1 = clip
    columns = x1 - x0
    target_stride, source_stride = target.width * 4, source.width * 4
    if layer_pixels_native.opaque_over(
            target.data, target_stride, y0 * target_stride + x0 * 4,
            source.data, source_stride, (y0 - top) * source_stride + (x0 - left) * 4,
            columns, y1 - y0, x0 + phase, opacity):
        return
    if opacity < 255:
        scale = _layer_alpha_scale(opacity)
        for y in range(y0, y1):
            begin = ((y - top) * source.width + x0 - left) * 4
            start = (y * target.width + x0) * 4
            for offset in range(0, columns * 4, _PACKED_RGBA_BYTES):
                size = min(columns * 4 - offset, _PACKED_RGBA_BYTES)
                row = source.data[begin + offset:begin + offset + size]
                alpha = row[3::4].translate(scale)
                if alpha.count(0) != len(alpha):
                    dest = start + offset
                    target.data[dest:dest + size] = _lerp_opaque_layer_row(
                        row, target.data[dest:dest + size], alpha)
        return
    first_block = ((x0 + phase + 3) & ~3) - phase
    last_block = ((x1 + phase) & ~3) - phase
    for y in range(y0, y1):
        begin = ((y - top) * source.width + x0 - left) * 4
        row = source.data[begin:begin + columns * 4]
        opacities = row[3::4]
        start = (y * target.width + x0) * 4
        if opacities.count(255) == columns:
            target.data[start:start + len(row)] = row
            continue
        for index, alpha in enumerate(opacities):
            if not alpha:
                continue
            offset = index * 4
            dest = start + offset
            block = ((x0 + index + phase) & ~3) - phase
            if alpha == 255 and (not first_block <= block < last_block
                                 or opacities[block - x0:block - x0 + 4] == b"\xff\xff\xff\xff"):
                target.data[dest:dest + 4] = row[offset:offset + 4]
                continue
            for channel in range(3):
                value = target.data[dest + channel]
                target.data[dest + channel] = value + ((row[offset + channel] - value) * alpha >> 8)
