"""Image scaling methods exported by shrinkCopy.dll and layerExAreaAverage.dll."""

from ..tjs import layer_pixels_native
from . import PythonPlugin
from ..tjs.layer_pixels_native import fast_shrink
from .tjs import TjsRuntimeError, to_int, to_num
from .legacy_layer import _layer_pixels, _redraw_pixels
from .legacy_parsers import require


_UINT32_MASK = 0xFFFFFFFF


def _require_layer(context, value, method):
    if not context.tjs.is_instance(value, "Layer") or not context.tjs.get_member(value, "hasImage"):
        raise TjsRuntimeError("Layer.%s requires a Layer with an image" % method)
    return _layer_pixels(context, value)


def _axis_weights(start, length, output, difference, positions):
    ratio = length / output
    unit = 256
    if ratio <= 1 / 16:
        unit = max(1, unit // int((2 / 16) / ratio))
    result = []
    for position in positions:
        left = (position - difference) * ratio
        right = left + ratio
        first, last = int(left), int(right)
        color_first = unit - int((left - first) * unit)
        color_last = int((right - last) * unit)
        total = color_first + color_last + (last - first - 1) * unit
        if position in (positions.start, positions.stop - 1):
            left, right = max(0, left), min(length, right)
        first, last = int(left), int(right)
        alpha_first = unit - int((left - first) * unit)
        alpha_last = int((right - last) * unit)
        entries = [(start + first, alpha_first, color_first)]
        entries.extend((start + pixel, unit, unit) for pixel in range(first + 1, last))
        entries.append((start + last, alpha_last, color_last))
        result.append((total, entries))
    return result


def _source_rect_clip(source, dx, dy, dw, dh, sx, sy, sw, sh):
    zx, zy = dw / float(sw), dh / float(sh)
    if sx + sw <= 0 or sy + sh <= 0 or sx >= source.width or sy >= source.height:
        return None
    if sx < 0:
        sw += sx
        cut = zx * -sx
        dw -= cut
        sx = 0
        dx += cut
    if sy < 0:
        sh += sy
        cut = zy * -sy
        dh -= cut
        sy = 0
        dy += cut
    cut = sx + sw - source.width
    if cut > 0:
        sw -= cut
        dw -= zx * cut
    cut = sy + sh - source.height
    if cut > 0:
        sh -= cut
        dh -= zy * cut
    return dx, dy, dw, dh, sx, sy, sw, sh


def _shrink_bounds(destination, dx, dy, dw, dh):
    left, top = int(dx), int(dy)
    width, height = int(dx + dw) - left, int(dy + dh) - top
    if dx + dw > left + width:
        width += 1
    if dy + dh > top + height:
        height += 1
    if left + width <= 0 or top + height <= 0 or left >= destination.width or top >= destination.height:
        return None
    source_x, source_y = max(0, -left), max(0, -top)
    end_x, end_y = min(destination.width - left, width), min(destination.height - top, height)
    return left, top, source_x, source_y, end_x, end_y


def _shrink_copy(context, destination_layer, args):
    require(args, 9, "Layer.shrinkCopy")
    dx, dy, dw, dh = map(to_num, args[:4])
    source_layer = args[4]
    sx, sy, sw, sh = map(to_int, args[5:9])
    source = _require_layer(context, source_layer, "shrinkCopy")
    destination = _require_layer(context, destination_layer, "shrinkCopy")
    if sw <= 0 or sh <= 0 or dw <= 0 or dh <= 0 or sw < int(dw) or sh < int(dh):
        raise TjsRuntimeError("Invalid Layer.shrinkCopy size")
    clipped = _source_rect_clip(source, dx, dy, dw, dh, sx, sy, sw, sh)
    if clipped is None:
        return
    dx, dy, dw, dh, sx, sy, sw, sh = clipped
    bounds = _shrink_bounds(destination, dx, dy, dw, dh)
    if bounds is None:
        return
    left, top, source_x, source_y, end_x, end_y = bounds
    width, height = end_x - source_x, end_y - source_y
    x_difference, y_difference = dx - left, dy - top
    if width <= 0 or height <= 0:
        return
    horizontal = _axis_weights(sx, sw, dw, x_difference, range(source_x, end_x))
    vertical = _axis_weights(sy, sh, dh, y_difference, range(source_y, end_y))
    source_data = source.data
    output = destination.writable_data()
    if layer_pixels_native.shrink_copy(output, source_data, (destination.width, destination.height),
                                       (source.width, source.height), (left + source_x, top + source_y, width, height),
                                       horizontal, vertical):
        context.layer_mark_modified(destination_layer, destination)
        return
    stride = source.width * 4
    for row, (v_total, v_entries) in enumerate(vertical):
        target_y = top + source_y + row
        for column, (h_total, h_entries) in enumerate(horizontal):
            divisor = (h_total * v_total) & _UINT32_MASK
            if not divisor:
                continue
            red = green = blue = alpha = 0
            for y, alpha_y, color_y in v_entries:
                if not alpha_y or not 0 <= y < source.height:
                    continue
                for x, alpha_x, color_x in h_entries:
                    if not alpha_x or not 0 <= x < source.width:
                        continue
                    offset = y * stride + x * 4
                    color_weight = (color_x * color_y) & _UINT32_MASK
                    red += source_data[offset] * color_weight
                    green += source_data[offset + 1] * color_weight
                    blue += source_data[offset + 2] * color_weight
                    alpha += source_data[offset + 3] * alpha_x * alpha_y
            target = (target_y * destination.width + left + source_x + column) * 4
            output[target:target + 4] = bytes(((value & _UINT32_MASK) // divisor) & 255
                                             for value in (red, green, blue, alpha))
    context.layer_mark_modified(destination_layer, destination)


def _fast_shrink_size(source_width, source_height, step_x, step_y):
    return (source_width + step_x - 1) // step_x, (source_height + step_y - 1) // step_y


def _write_fast_shrink(source, source_width, source_height, step_x, step_y,
                       width, height, output, output_width):
    for y in range(height):
        top = y * step_y
        bottom = min(top + step_y, source_height)
        for x in range(width):
            left = x * step_x
            right = min(left + step_x, source_width)
            sums = [0, 0, 0]
            for row in range(top, bottom):
                first = (row * source_width + left) * 4
                end = first + (right - left) * 4
                for channel in range(3):
                    sums[channel] += sum(source[first + channel:end:4]) // (right - left)
            offset = (y * output_width + x) * 4
            output[offset:offset + 4] = bytes([value // (bottom - top) for value in sums] + [255])


def _fast_shrink_rgba(source, source_width, source_height, step_x, step_y):
    width, height = _fast_shrink_size(source_width, source_height, step_x, step_y)
    output = bytearray(width * height * 4)
    if not fast_shrink(output, source, source_width, source_height, width, height, step_x, step_y):
        _write_fast_shrink(source, source_width, source_height, step_x, step_y,
                           width, height, output, width)
    return bytes(output)


def _shrink_copy_fast(context, cached_shrink, destination_layer, args):
    require(args, 2, "Layer.shrinkCopyFast")
    source = _require_layer(context, args[0], "shrinkCopyFast").share()
    _require_layer(context, destination_layer, "shrinkCopyFast")
    step_x = to_int(args[1])
    step_y = (to_int(args[2]) if len(args) > 2 else 0) or step_x
    if step_x <= 0 or step_y <= 0:
        raise TjsRuntimeError("Invalid Layer.shrinkCopyFast step")

    width, height = _fast_shrink_size(source.width, source.height, step_x, step_y)
    resize = context.tjs.get_member(destination_layer, "setImageSize")
    context.tjs.call_function(resize, destination_layer, [width, height])
    destination = _require_layer(context, destination_layer, "shrinkCopyFast")
    output = destination.writable_data()
    output_size = width * height * 4
    # Script can override setImageSize, including leaving the destination smaller.
    if (source.width * source.height >= 64
            and destination.width >= width and destination.height >= height
            and len(output) == destination.width * destination.height * 4
            and cached_shrink.accepts_size(len(source.data), output_size)):
        rgba = cached_shrink(bytes(source.data), source.width, source.height, step_x, step_y)
        if destination.width == width:
            output[:output_size] = rgba
        else:
            row_size = width * 4
            stride = destination.width * 4
            for row in range(height):
                start = row * stride
                first = row * row_size
                output[start:start + row_size] = rgba[first:first + row_size]
    else:
        _write_fast_shrink(source.data, source.width, source.height, step_x, step_y,
                           width, height, output, destination.width)
    context.layer_mark_modified(destination_layer, destination)


def install_shrink_copy(context):
    cached_shrink = context.pure("shrinkCopyFast.rgba", _fast_shrink_rgba)
    context.method("Layer.shrinkCopy", lambda this, args: _shrink_copy(context, this, args))
    context.method("Layer.shrinkCopyFast", lambda this, args: _shrink_copy_fast(context, cached_shrink, this, args))


def _average_fixed_sum(total, area):
    # Original fixdot accumulators are signed 32-bit integers.
    total = ((total + (1 << 31)) & _UINT32_MASK) - (1 << 31)
    area = ((area + (1 << 31)) & _UINT32_MASK) - (1 << 31)
    value = abs(total) // abs(area)
    return (-value if (total < 0) != (area < 0) else value) & 255


def _stretch_copy_aa(context, destination_layer, args):
    require(args, 9, "Layer.stretchCopyAA")
    dx, dy, dw, dh = map(to_int, args[:4])
    source_layer = args[4]
    sx, sy, sw, sh = map(to_int, args[5:9])
    source = _require_layer(context, source_layer, "stretchCopyAA")
    destination = _require_layer(context, destination_layer, "stretchCopyAA")
    if dw > sw or dh > sh:
        raise TjsRuntimeError("stretchCopyAA cannot enlarge images")
    if min(dx, dy, sx, sy) < 0:
        raise TjsRuntimeError("Layer.stretchCopyAA source and destination positions must be nonnegative")
    if min(dw, dh, sw, sh) <= 0:
        _redraw_pixels(context, destination_layer, destination, (dx, dy, dw, dh))
        return

    if dx + dw > destination.width:
        clipped_width = destination.width - dx
        sw = int(float(sw) * (float(clipped_width) / float(dw)))
        dw = clipped_width
    if sx + sw > source.width:
        clipped_width = source.width - sx
        dw = int(float(dw) * (float(clipped_width) / float(sw)))
        sw = clipped_width
    if dy + dh > destination.height:
        clipped_height = destination.height - dy
        sh = int(float(sh) * (float(clipped_height) / float(dh)))
        dh = clipped_height
    if sy + sh > source.height:
        clipped_height = source.height - sy
        dh = int(float(dh) * (float(clipped_height) / float(sh)))
        sh = clipped_height
    if min(dw, dh, sw, sh) <= 0:
        _redraw_pixels(context, destination_layer, destination, (dx, dy, dw, dh))
        return

    fixed = 1 << 12
    ratio_x, ratio_y = (sw * fixed) // dw, (sh * fixed) // dh
    horizontal = []
    vertical = []
    for x in range(dw):
        left = sx * fixed + x * ratio_x
        right = left + ratio_x
        horizontal.append((left, right))
    for y in range(dh):
        top = sy * fixed + y * ratio_y
        bottom = top + ratio_y
        vertical.append((top, bottom))

    source_data = source.data
    output = destination.writable_data()
    if layer_pixels_native.stretch_copy_aa(output, source_data, (destination.width, destination.height),
                                           (source.width, source.height), (dx, dy, dw, dh), (sx, sy, sw, sh)):
        _redraw_pixels(context, destination_layer, destination, (dx, dy, dw, dh))
        return
    source_stride = source.width * 4
    for y, (top, bottom) in enumerate(vertical):
        source_top, source_bottom = top >> 12, (bottom + fixed - 1) >> 12
        for x, (left, right) in enumerate(horizontal):
            source_left, source_right = left >> 12, (right + fixed - 1) >> 12
            alpha_sum = red_sum = green_sum = blue_sum = 0
            total_alpha_area = total_rgb_area = 0
            for source_y in range(source_top, min(source_bottom, source.height - 1)):
                y0 = max(top, source_y * fixed)
                y1 = min(bottom, (source_y + 1) * fixed)
                height = y1 - y0
                if height <= 0:
                    continue
                for source_x in range(source_left, min(source_right, source.width - 1)):
                    x0 = max(left, source_x * fixed)
                    x1 = min(right, (source_x + 1) * fixed)
                    area = ((x1 - x0) * height) >> 12
                    if area <= 0:
                        continue
                    offset = source_y * source_stride + source_x * 4
                    alpha = source_data[offset + 3]
                    total_alpha_area += area
                    alpha_sum += alpha * area
                    color_area = (area * alpha) >> 8
                    red_sum += source_data[offset] * color_area
                    green_sum += source_data[offset + 1] * color_area
                    blue_sum += source_data[offset + 2] * color_area
                    total_rgb_area += color_area
            if not total_alpha_area & _UINT32_MASK:
                continue
            if total_rgb_area & _UINT32_MASK:
                red, green, blue = (_average_fixed_sum(channel, total_rgb_area)
                                    for channel in (red_sum, green_sum, blue_sum))
            else:
                red = green = blue = 0
            alpha = _average_fixed_sum(alpha_sum, total_alpha_area)
            target = ((dy + y) * destination.width + dx + x) * 4
            output[target:target + 4] = bytes((red, green, blue, alpha))
    _redraw_pixels(context, destination_layer, destination, (dx, dy, dw, dh))


def install_area_average(context):
    context.method("Layer.stretchCopyAA", lambda this, args: _stretch_copy_aa(context, this, args))


PLUGINS = (
    PythonPlugin("shrinkcopy.dll", install_shrink_copy),
    PythonPlugin("layerexareaaverage.dll", install_area_average),
)
