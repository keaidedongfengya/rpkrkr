"""Layer alpha and province operations provided by layerExBTOA.dll."""

from ..tjs import layer_pixels_native
from . import PythonPlugin
from .legacy_parsers import require
from .tjs import TjsArray, TjsRuntimeError, krkr_int32, to_int


def _within_byte(value):
    return 0 <= value <= 255


def _optional(args, index, default):
    return krkr_int32(args[index]) if len(args) > index and args[index] is not None else default


def _intersection(destination, source, width, dest_lo, dest_hi, source_hi):
    start = max(0, dest_lo - destination, -source)
    end = min(width, dest_hi - destination, source_hi - source)
    return destination + start, source + start, max(0, end - start)


def _scale(value, alpha):
    product = value * alpha
    return (product + (product >> 7)) >> 8


def _match_byte(value):
    return bytes(value) + b"\xff" + bytes(255 - value)


def _blend_selected(original, replacement, mask):
    old = int.from_bytes(original, "little")
    new = int.from_bytes(replacement, "little")
    return ((old & ~mask) | (new & mask)).to_bytes(len(original), "little")


def install(context):
    def layer_image(layer, error):
        if not context.tjs.is_instance(layer, "Layer") or not context.tjs.get_member(layer, "hasImage"):
            raise TjsRuntimeError(error)
        return context.layer_pixels(layer)

    def clip(layer, pixels, error):
        left, top, right, bottom = pixels.bounds(context.layer_clip(layer))
        if right <= left or bottom <= top:
            raise TjsRuntimeError(error)
        return left, top, right, bottom

    def redraw(layer, pixels, rect):
        context.layer_mark_modified(layer, pixels)
        update = context.tjs.get_member(layer, "update")
        context.tjs.invoke(update, layer, list(rect))

    def copy_blue(layer, horizontal):
        pixels = layer_image(layer, "dest must be Layer.")
        width = pixels.width // 2 if horizontal else pixels.width
        height = pixels.height if horizontal else pixels.height // 2
        stride = pixels.width * 4
        offset = width * 4 if horizontal else height * stride
        data = pixels.writable_data()
        for start in range(0, height * stride, stride):
            data[start + 3:start + width * 4:4] = data[start + offset + 2:start + offset + width * 4:4]
        redraw(layer, pixels, (0, 0, width, height))

    def fill_alpha(layer, args):
        error = "dest must be Layer."
        pixels = layer_image(layer, error)
        left, top, right, bottom = clip(layer, pixels, error)
        data = pixels.writable_data()
        row = b"\xff" * (right - left)
        for y in range(top, bottom):
            start = y * pixels.width
            data[(start + left) * 4 + 3:(start + right) * 4:4] = row
        redraw(layer, pixels, (left, top, right - left, bottom - top))

    def province_for_write(layer, pixels):
        context.layer_mark_modified(layer)
        if pixels.province is None:
            pixels.replace_province(bytearray(pixels.width * pixels.height))
        pixels.independ("province")
        return pixels.province

    def copy_province(layer, args):
        threshold, matched, other = (_optional(args, index, value)
                                     for index, value in enumerate((-1, 1, 0)))
        error = "src must be Layer."
        pixels = layer_image(layer, error)
        left, top, right, bottom = clip(layer, pixels, error)
        province = province_for_write(layer, pixels)
        if threshold >= 0 and not ((_within_byte(matched) and threshold < 256) or _within_byte(other)):
            return
        table = None
        if threshold >= 0 and _within_byte(matched) and _within_byte(other):
            cutoff = min(256, threshold)
            table = bytes([other]) * cutoff + bytes([matched]) * (256 - cutoff)
        for y in range(top, bottom):
            start, end = y * pixels.width + left, y * pixels.width + right
            alpha = pixels.data[start * 4 + 3:end * 4:4]
            if threshold < 0:
                province[start:end] = alpha
                continue
            if table is not None:
                province[start:start + len(alpha)] = alpha.translate(table)
                continue
            for index, value in enumerate(alpha, start):
                entry = matched if value >= threshold else other
                if _within_byte(entry):
                    province[index] = entry
        redraw(layer, pixels, (left, top, right - left, bottom - top))

    def apply_rect(layer, args, mask):
        require(args, 7, "Layer.clipAlphaRect" if mask else "Layer.overwrapRect")
        x, y = map(krkr_int32, args[:2])
        sx, sy, width, height = map(krkr_int32, args[3:7])
        if width <= 0 or height <= 0:
            raise TjsRuntimeError("Invalid rectangle size")
        error = "dest must be Layer."
        pixels = layer_image(layer, error)
        left, top, right, bottom = clip(layer, pixels, error)
        source = layer_image(args[2], "src must be Layer.")
        x, sx, width = _intersection(x, sx, width, left, right, source.width)
        y, sy, height = _intersection(y, sy, height, top, bottom, source.height)
        option = _optional(args, 7, -1)
        clear = mask and _within_byte(option)
        threshold = option if _within_byte(option) else 1
        add_alpha = mask and context.tjs.get_member(layer, "type") == 12
        # The original walks forward on self-copies and reads the current bitmap.
        source_data = source.data
        data = pixels.writable_data()
        context.layer_mark_modified(layer)
        if source is pixels:
            source_data = data
        if not width or not height:
            if clear:
                for row in range(top, bottom):
                    start = row * pixels.width + left
                    data[start * 4 + 3:(start + right - left) * 4:4] = bytes([option]) * (right - left)
                redraw(layer, pixels, (left, top, right - left, bottom - top))
            return

        clear_table = (bytes(_scale(value, option) for value in range(256))
                       if clear and add_alpha and option < 255 else None)

        def clear_span(row, start, stop):
            base = row * pixels.width * 4
            if add_alpha:
                if clear_table is not None:
                    first, last = base + start * 4, base + stop * 4
                    data[first:last] = data[first:last].translate(clear_table)
            else:
                data[base + start * 4 + 3:base + stop * 4:4] = bytes([option]) * (stop - start)

        if clear:
            for row in range(top, y):
                clear_span(row, left, right)
            for row in range(y + height, bottom):
                clear_span(row, left, right)
        applied = layer_pixels_native.btoa_rect(
            data, pixels.width * 4, (y * pixels.width + x) * 4,
            source_data, source.width * 4, (sy * source.width + sx) * 4,
            width, height, int(add_alpha) if mask else 2, threshold,
        )
        for row in range(height):
            if clear:
                clear_span(y + row, left, x)
            if not applied:
                dst = ((y + row) * pixels.width + x) * 4
                src = ((sy + row) * source.width + sx) * 4
                for col in range(0, width * 4, 4):
                    target, origin = dst + col, src + col
                    alpha = source_data[origin + 3]
                    if add_alpha:
                        for index in range(target, target + 4):
                            data[index] = _scale(data[index], alpha)
                    elif mask:
                        data[target + 3] = _scale(data[target + 3], alpha)
                    elif alpha >= threshold:
                        data[target:target + 4] = source_data[origin:origin + 4]
            if clear:
                clear_span(y + row, x + width, right)
        if mask:
            rect = (left, top, right - left, bottom - top) if clear else (x, y, width, height)
            redraw(layer, pixels, rect)
        else:
            context.layer_mark_modified(layer, pixels)

    def fill_by_province(layer, args):
        require(args, 2, "Layer.fillByProvince")
        index, color = map(to_int, args[:2])
        rgba = bytes((color >> bits) & 255 for bits in (16, 8, 0, 24))
        error = "must be Layer."
        pixels = layer_image(layer, error)
        left, top, right, bottom = clip(layer, pixels, error)
        if pixels.province is None:
            raise TjsRuntimeError("no province image.")
        data = pixels.writable_data()
        table = _match_byte(index & 255)
        row_width = right - left
        replacements = tuple(bytes((channel,)) * row_width for channel in rgba)
        for y in range(top, bottom):
            start = y * pixels.width + left
            mask = int.from_bytes(pixels.province[start:start + row_width].translate(table), "little")
            if mask:
                first, last = start * 4, (start + row_width) * 4
                for offset, replacement in enumerate(replacements):
                    stride = slice(first + offset, last, 4)
                    data[stride] = _blend_selected(data[stride], replacement, mask)
        redraw(layer, pixels, (left, top, right - left, bottom - top))

    def fill_to_province(layer, args):
        require(args, 2, "Layer.fillToProvince")
        color, index = map(to_int, args[:2])
        # The reference compares RGB after converting the color to unsigned.
        rgb = bytes((color >> bits) & 255 for bits in (16, 8, 0))
        threshold = _optional(args, 2, 64)
        error = "src must be Layer."
        pixels = layer_image(layer, error)
        left, top, right, bottom = clip(layer, pixels, error)
        province = province_for_write(layer, pixels)
        x_min, x_max, y_min, y_max = right, -1, bottom, -1
        row_width = right - left
        replacement = bytes((index & 255,)) * row_width
        tables = tuple(_match_byte(value) for value in rgb)
        cutoff = max(0, min(threshold, 256))
        alpha_table = bytes(cutoff) + b"\xff" * (256 - cutoff)
        for y in range(top, bottom) if cutoff < 256 else ():
            first, last = y * pixels.width + left, y * pixels.width + right
            mask = int.from_bytes(pixels.data[first * 4:last * 4:4].translate(tables[0]), "little")
            for offset, table in enumerate((*tables[1:], alpha_table), 1):
                mask &= int.from_bytes(pixels.data[first * 4 + offset:last * 4:4].translate(table), "little")
            if mask:
                province[first:last] = _blend_selected(province[first:last], replacement, mask)
                selected = mask.to_bytes(row_width, "little")
                x_min = min(x_min, right - len(selected.lstrip(b"\0")))
                x_max = max(x_max, left + len(selected.rstrip(b"\0")) - 1)
                y_min, y_max = min(y_min, y), y
        redraw(layer, pixels, (left, top, right - left, bottom - top))
        if x_max >= 0:
            # The plugin adds the clip origin to its reported width and height.
            return TjsArray([x_min, y_min, x_max - x_min + left + 1, y_max - y_min + top + 1])

    context.method("Layer.copyRightBlueToLeftAlpha", lambda layer, args: copy_blue(layer, True))
    context.method("Layer.copyBottomBlueToTopAlpha", lambda layer, args: copy_blue(layer, False))
    context.method("Layer.fillAlpha", fill_alpha)
    context.method("Layer.copyAlphaToProvince", copy_province)
    context.method("Layer.clipAlphaRect", lambda layer, args: apply_rect(layer, args, True))
    context.method("Layer.overwrapRect", lambda layer, args: apply_rect(layer, args, False))
    context.method("Layer.fillByProvince", fill_by_province)
    context.method("Layer.fillToProvince", fill_to_province)


PLUGINS = (PythonPlugin("layerexbtoa.dll", install),)
