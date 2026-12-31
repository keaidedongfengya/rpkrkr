"""KiriKiri 2 plugins operating on the compatibility layer's RGBA pixels."""

import math
import struct
import zlib
from functools import lru_cache
from queue import Empty, SimpleQueue
from threading import Event
from weakref import WeakKeyDictionary

from . import PythonPlugin
from .tjs import NULL, TjsObject, TjsRuntimeError, to_int, to_num, to_str
from ..tjs import layer_pixels_native
from ..tjs.layer_pixels import rgba_differences
from ..tjs.layer_pixels_native import modulate_rgba
from ..utils.script_fix import png_storage_name
from ..utils.tlg import _png_chunk, encode_png
from .legacy_parsers import require


def _layer_pixels(context, layer):
    if not context.tjs.is_instance(layer, "Layer"):
        raise TjsRuntimeError("A Layer is required")
    return context.layer_pixels(layer)


def _redraw_pixels(context, layer, pixels, rect):
    context.layer_mark_modified(layer, pixels)
    update = context.tjs.get_member(layer, "update")
    context.tjs.invoke(update, layer, list(rect))


def install_raster(context):
    def copy_raster(this, args):
        require(args, 5, "Layer.copyRaster")
        destination = _layer_pixels(context, this)
        source = _layer_pixels(context, args[0])
        width, height = destination.width, destination.height
        if (width, height) != (source.width, source.height):
            context.layer_mark_modified(this)
            return
        amplitude, lines, cycle, time = map(to_int, args[1:5])
        if lines == 0 or cycle == 0:
            raise TjsRuntimeError("Layer.copyRaster requires a nonzero line period and cycle")
        step = math.tau / lines
        phase = -step * time / cycle * (height // 2)
        stride = width * 4
        data = destination.writable_data()
        for row in range(0, stride * height, stride):
            shift = int(math.sin(phase) * amplitude)
            phase += step
            count = (width - abs(shift)) * 4
            if count > 0:
                read = row + max(0, -shift) * 4
                write = row + max(0, shift) * 4
                data[write:write + count] = source.data[read:read + count]
        # The original leaves invalidation to the script's next Layer.update.
        context.layer_mark_modified(this, destination)

    context.method("Layer.copyRaster", copy_raster)


def _byte(value):
    return max(0, min(255, value))


def _float32(value):
    return struct.unpack("<f", struct.pack("<f", value))[0]


def _hue_value(low, high, hue, maximum):
    hue %= maximum
    if hue < maximum / 6:
        return low + (high - low) * hue * 6 / maximum
    if hue < maximum / 2:
        return high
    if hue < maximum * (2 / 3):
        return low + (high - low) * (maximum * (2 / 3) - hue) * 6 / maximum
    return low


def _colorize_channels(lightness, hue, saturation):
    high = lightness * (1 + saturation) if lightness <= 0.5 else lightness + saturation - lightness * saturation
    low = 2 * lightness - high
    return (int(255 * _hue_value(low, high, angle, 360)) for angle in (hue + 120, hue, hue - 120))


def _colorized(red, green, blue, hue, saturation, weight):
    lightness = ((max(red, green, blue) + min(red, green, blue)) * 255 + 255) // 510 / 255
    adjusted = _colorize_channels(lightness, hue, saturation)
    return tuple((channel * weight + original * (256 - weight)) >> 8
                 for channel, original in zip(adjusted, (red, green, blue)))


@lru_cache(maxsize=64)
def _colorize_palette(hue, saturation):
    return bytes(channel for value in range(256) for channel in _colorize_channels(value / 255, hue, saturation))


def _modulated(red, green, blue, hue, saturation, lightness):
    red, green, blue = red / 255, green / 255, blue / 255
    maximum, minimum = max(red, green, blue), min(red, green, blue)
    delta, total = maximum - minimum, maximum + minimum
    l = total / 2
    if delta:
        s = delta / (total if l < 0.5 else 2 - total)
        if maximum == red:
            sector = (green - blue) / delta
        elif maximum == green:
            sector = 2 + (blue - red) / delta
        else:
            sector = 4 + (red - green) / delta
        hue += sector / 6
    else:
        s = 0
    s += (1 - s if saturation > 0 else s) * saturation
    l += (1 - l if lightness > 0 else l) * lightness
    if s == 0:
        return (int(l * 255) & 255,) * 3
    high = l * (1 + s) if l <= 0.5 else l + s - l * s
    low = 2 * l - high
    return tuple(int(255 * _hue_value(low, high, angle, 1)) & 255
                 for angle in (hue + 1 / 3, hue, hue - 1 / 3))


def _edit_rgb(data, transform):
    for i in range(0, len(data), 4):
        data[i:i + 3] = bytes(transform(data[i], data[i + 1], data[i + 2]))


def _colorize_rgba(source, hue, saturation, weight, pixel_ops=None):
    data = bytearray(source)
    _do_colorize(data, hue, saturation, weight, pixel_ops)
    return bytes(data)


def _do_colorize(data, hue, saturation, weight, pixel_ops):
    if pixel_ops is not None and 4096 <= len(data) <= 16_777_216 * 4 and len(data) % 4 == 0:
        if weight:
            pixel_ops.lightness_rgb_into(data, len(data) // 4, 1, _colorize_palette(hue, saturation), weight=weight)
    else:
        _edit_rgb(data, lambda r, g, b: _colorized(r, g, b, hue, saturation, weight))


def install_image(context):
    def prepare_colorize(source, hue, saturation, weight):
        return _colorize_rgba(source, hue, saturation, weight, context.pixels)

    cached_colorize = context.pure("colorize.rgba", prepare_colorize)
    rand_state = 1

    def random_value():
        nonlocal rand_state
        rand_state = (214013 * rand_state + 2531011) & 0xffffffff
        return (rand_state >> 16) & 0x7fff

    def edit(layer, transform):
        pixels = _layer_pixels(context, layer)
        _edit_rgb(pixels.writable_data(), transform)
        context.layer_commit_pixels(layer, pixels, clear_pending=True)

    def light(this, args):
        require(args, 2, "Layer.light")
        brightness, contrast = map(to_int, args[:2])
        scale = _float32((100 + contrast) / 100)
        table = bytes(_byte(int(_float32(_float32((i - 128) * scale) + brightness + 128)))
                      for i in range(256))
        pixels = _layer_pixels(context, this)
        data = pixels.writable_data()
        if len(data) % 4:
            _edit_rgb(data, lambda r, g, b: (table[r], table[g], table[b]))
        else:
            for channel in range(3):
                data[channel::4] = data[channel::4].translate(table)
        context.layer_commit_pixels(this, pixels, clear_pending=True)

    def colorize(this, args):
        require(args, 3, "Layer.colorize")
        hue = (to_int(args[0]) & 255) * 360 / 255
        saturation = (to_int(args[1]) & 255) / 255
        blend = max(0.0, min(1.0, to_num(args[2])))
        weight = 256 if blend > 0.999 else int(256 * blend)
        pixels = _layer_pixels(context, this)
        data = pixels.writable_data()
        if len(data) >= 16 * 4 and len(data) % 4 == 0 and cached_colorize.accepts_size(len(data), len(data)):
            data[:] = cached_colorize(bytes(data), hue, saturation, weight)
        else:
            _do_colorize(data, hue, saturation, weight, context.pixels)
        context.layer_commit_pixels(this, pixels, clear_pending=True)

    def modulate(this, args):
        require(args, 3, "Layer.modulate")
        hue, saturation, lightness = map(to_int, args[:3])
        h, s, l = _float32(hue / 360), _float32(saturation / 100), _float32(lightness / 100)
        pixels = _layer_pixels(context, this)
        data = pixels.writable_data()
        if not modulate_rgba(data, h, s, l):
            _edit_rgb(data, lambda r, g, b: _modulated(r, g, b, h, s, l))
        context.layer_commit_pixels(this, pixels, clear_pending=True)

    def noise(this, args):
        require(args, 1, "Layer.noise")
        level = to_int(args[0])

        def noisy(r, g, b):
            result = [_byte(channel + int((random_value() / 32767 - 0.5) * level)) for channel in (b, g, r)]
            return result[::-1]

        edit(this, noisy)

    def white_noise(this, args):
        edit(this, lambda r, g, b: (random_value() // 128,) * 3)

    for name, callback in {"light": light, "colorize": colorize, "modulate": modulate,
                           "noise": noise, "generateWhiteNoise": white_noise}.items():
        context.method("Layer." + name, callback)


def install_save(context):
    tjs = context.tjs
    storage = context.storage
    sessions = WeakKeyDictionary()
    running = set()

    def cancel_running():
        for cancelled in running:
            cancelled.set()

    context.defer(cancel_running)

    def png_tags(tags):
        if tags in (None, NULL):
            return []
        chunks = []
        for chunk, x, y, unit, measure in ((b"pHYs", "reso_x", "reso_y", "reso_unit", "meter"),
                                          (b"oFFs", "offs_x", "offs_y", "offs_unit", "micrometer"),
                                          (b"vpAg", "vpag_w", "vpag_h", "vpag_unit", "micrometer")):
            left, right = tjs.get_member(tags, x), tjs.get_member(tags, y)
            if left is not None or right is not None:
                units = tjs.get_member(tags, unit)
                data = struct.pack(">IIB", to_int(left) & 0xffffffff, to_int(right) & 0xffffffff,
                                   int(units == measure or units == 1))
                chunks.append(_png_chunk(chunk, data))
        return chunks

    def tlg_tags(tags):
        chunks = []
        if isinstance(tags, TjsObject):
            for key, value in tags.props.items():
                keyword = to_str(key).encode("latin-1", errors="replace")
                if (not 1 <= len(keyword) <= 79 or keyword != b" ".join(keyword.split())
                        or any(b < 32 or 126 < b < 161 for b in keyword)):
                    continue
                text = to_str(value).replace("\0", "\ufffd").encode("utf-8")
                chunks.append(_png_chunk(b"iTXt", keyword + b"\0" * 5 + text))
        return chunks

    def as_png(layer, level, chunks=()):
        pixels = _layer_pixels(context, layer)
        if not -1 <= level <= 9:
            raise TjsRuntimeError("Invalid PNG compression level")
        raw = encode_png(pixels.width, pixels.height, pixels.data, level)
        # PNG signature followed by the fixed-length IHDR chunk.
        return raw[:33] + b"".join(chunks) + raw[33:] if chunks else raw

    def png_level(tags):
        value = tjs.get_member(tags, "comp_lv")
        return -1 if value is None else to_int(value)

    def png_storage(this, args):
        require(args, 1, "Layer.saveLayerImagePng")
        name = to_str(args[0])
        if context.storage.host_storage_unavailable(name):
            return
        tags = args[1] if len(args) > 1 else None
        storage.storage_write(name, as_png(this, png_level(tags), png_tags(tags)))

    def png_octet(this, args):
        return as_png(this, to_int(args[0]) if args else 1)

    def tlg_storage(this, args):
        require(args, 1, "Layer.saveLayerImageTlg5")
        name = to_str(args[0])
        if context.storage.host_storage_unavailable(name):
            return
        if not name or name.endswith(("/", "\\", ">")):
            raise TjsRuntimeError("Layer.saveLayerImageTlg5 requires a file name")
        tags = args[1] if len(args) > 1 else None
        storage.storage_write(png_storage_name(name), as_png(this, -1, tlg_tags(tags)))
        context.clear_graphic_cache()

    def start_save(window, args):
        require(args, 3, "Window.startSaveLayerImage")
        source, name, tags = args[0], to_str(args[1]), args[2]
        pixels = _layer_pixels(context, source).share()
        direct_png = name.casefold().endswith(".png")
        level, chunks = (png_level(tags), png_tags(tags)) if direct_png else (-1, tlg_tags(tags))
        target = name if direct_png else png_storage_name(name)
        parent = tjs.get_member(window, "primaryLayer")
        if parent in (None, NULL):
            raise TjsRuntimeError("Window.startSaveLayerImage requires a primary layer")
        layer_class = tjs.get_global("Layer")
        snapshot = tjs.construct(layer_class, [window, parent], resolve_name=False)
        tjs.set_member(snapshot, "name", "saveLayer:" + name)
        snapshot.set("visible", False)
        try:
            tjs.call_class_method(layer_class, "assignImages", snapshot, [source], resolve_name=False)
        except BaseException:
            tjs.set_member(snapshot, "parent", NULL)
            raise

        slots = sessions.setdefault(window, {})
        handle = next(index for index in range(len(slots) + 1) if index not in slots)
        cancelled = slots[handle] = Event()
        running.add(cancelled)
        events = SimpleQueue()

        def current():
            return slots.get(handle) is cancelled

        def notify(method, value):
            callback = tjs.get_member(window, method, ignore_property=True)
            if callback is not None:
                tjs.call_function(callback, window, [handle, value, snapshot, name], result_required=False)

        def encode():
            if storage.host_storage_unavailable(name):
                raise PermissionError(name)
            if not name or name.endswith(("/", "\\", ">")):
                raise ValueError("Invalid image storage name")
            with storage.storage_output(target) as output:
                yield from _save_png_rows(output, pixels, level, chunks, cancelled)

        def run():
            try:
                yield from encode()
            except _SaveCancelled:
                return False
            except Exception as error:
                storage.log("Window.startSaveLayerImage %s: %s" % (name, error))
                return False
            return True

        def worker():
            while True:
                try:
                    events.put(next(save))
                except StopIteration as done:
                    events.put(done)
                    break

        def finish(success):
            notify_done = current() and not window.invalid
            if current():
                del slots[handle]
            running.remove(cancelled)
            try:
                if success:
                    context.clear_graphic_cache()
                if notify_done:
                    notify("onSaveLayerImageDone", int(cancelled.is_set() or not success))
            finally:
                if not snapshot.invalid:
                    tjs.set_member(snapshot, "parent", NULL)

        def poll():
            if window.invalid:
                cancelled.set()
            complete = False
            try:
                while True:
                    try:
                        event = events.get_nowait() if background else next(save)
                    except Empty:
                        return
                    except StopIteration as done:
                        event = done
                    if isinstance(event, StopIteration):
                        complete = True
                        finish(event.value)
                        return
                    if current() and not window.invalid:
                        notify("onSaveLayerImageProgress", event)
                    if not background:
                        return
            finally:
                if not complete:
                    context.schedule(0, poll)

        save = run()
        try:
            background = context.run_in_background(worker)
        except RuntimeError:
            background = False
        context.schedule(0, poll)
        return handle

    def cancel_save(window, args, stop=False):
        require(args, 1, "Window.stopSaveLayerImage" if stop else "Window.cancelSaveLayerImage")
        slots = sessions.get(window, {})
        handle = to_int(args[0])
        job = slots.pop(handle, None) if stop else slots.get(handle)
        if job is not None:
            job.set()

    context.method("Window.startSaveLayerImage", start_save)
    context.method("Window.cancelSaveLayerImage", cancel_save)
    context.method("Window.stopSaveLayerImage", lambda this, args: cancel_save(this, args, stop=True))

    def bounding_rect(width, indexes):
        left, top, right, bottom = width, None, 0, 0
        for i in indexes:
            y, x = divmod(i, width)
            left, right = min(left, x), max(right, x + 1)
            if top is None:
                top = y
            bottom = y + 1
        if top is None:
            return None
        return rect_result(left, top, right, bottom)

    def rect_result(left, top, right, bottom):
        result = TjsObject()
        result.props.update(x=left, y=top, w=right - left, h=bottom - top)
        return result

    def crop(this, args):
        pixels = _layer_pixels(context, this)
        width = pixels.width
        alphas = pixels.data[3::4]
        leading = len(alphas) - len(alphas.lstrip(b"\0"))
        if leading == len(alphas):
            return None
        top = leading // width
        bottom = (len(alphas.rstrip(b"\0")) - 1) // width + 1
        left, right = width, 0
        for y in range(top, bottom):
            row = alphas[y * width:(y + 1) * width]
            last = len(row.rstrip(b"\0"))
            if last:
                left = min(left, len(row) - len(row.lstrip(b"\0")))
                right = max(right, last)
                if left == 0 and right == width:
                    break
        return rect_result(left, top, right, bottom)

    def comparison(layer, reference):
        pixels, base = _layer_pixels(context, layer), _layer_pixels(context, reference)
        if (pixels.width, pixels.height) != (base.width, base.height):
            raise TjsRuntimeError("Different layer size.")
        return pixels, base

    def compare(this, args):
        require(args, 1, "Layer.getDiffRect")
        pixels, base = comparison(this, args[0])
        rect = rgba_differences(pixels.data, base.data, pixels.width, pixels.height, bounds=True)
        if rect is None:
            return None
        result = TjsObject()
        result.props.update(zip(("x", "y", "w", "h"), rect))
        return result

    def compare_pixels(this, args):
        require(args, 1, "Layer.getDiffPixel")
        pixels, base = comparison(this, args[0])

        def rgba(value):
            if value is None:
                return None
            packed = to_int(value)
            return bytes((packed >> shift) & 255 for shift in (16, 8, 0, 24))

        same, different = (rgba(args[index]) if index < len(args) else None for index in (1, 2))
        if same is None and different is None:
            return rgba_differences(pixels.data, base.data, pixels.width, pixels.height)
        data = pixels.writable_data()
        count = rgba_differences(data, base.data, pixels.width, pixels.height, same=same, changed=different)
        context.layer_mark_modified(this, pixels)
        return count

    def ooze_color(this, args):
        require(args, 1, "Layer.oozeColor")
        levels = to_int(args[0])
        if levels <= 0:
            raise TjsRuntimeError("Invalid level count.")
        pixels = _layer_pixels(context, this)
        width, height = pixels.width, pixels.height
        active = pixels.data[3::4]
        if 0 not in active:
            return
        data = pixels.writable_data()
        if active.count(0) == len(active):
            empty = bytes(len(active))
            data[0::4] = data[1::4] = data[2::4] = empty
            context.layer_mark_modified(this, pixels)
            return
        if layer_pixels_native.ooze_color(data, width, height, levels):
            context.layer_mark_modified(this, pixels)
            return
        for index, alpha in enumerate(active):
            if not alpha:
                offset = index * 4
                data[offset:offset + 3] = bytes(3)

        def neighbors(index):
            row, column = divmod(index, width)
            if column > 0:
                yield index - 1
            if column + 1 < width:
                yield index + 1
            if row > 0:
                yield index - width
            if row + 1 < height:
                yield index + width

        frontier = (index for index, alpha in enumerate(active) if alpha)
        for _ in range(levels):
            candidates = {neighbor for index in frontier for neighbor in neighbors(index) if not active[neighbor]}
            if not candidates:
                break
            for index in candidates:
                sources = [neighbor * 4 for neighbor in neighbors(index) if active[neighbor]]
                offset = index * 4
                for channel in range(3):
                    data[offset + channel] = sum(data[source + channel] for source in sources) // len(sources)
            for index in candidates:
                active[index] = 1
            frontier = candidates
        context.layer_mark_modified(this, pixels)

    def copy_blue_to_alpha(this, args):
        require(args, 1, "Layer.copyBlueToAlpha")
        source = _layer_pixels(context, args[0])
        destination = _layer_pixels(context, this)
        columns = min(source.width, destination.width) * 4
        data = destination.writable_data()
        for row in range(min(source.height, destination.height)):
            src_row = row * source.width * 4
            dst_row = row * destination.width * 4
            data[dst_row + 3:dst_row + columns:4] = source.data[src_row + 2:src_row + columns:4]
        context.layer_mark_modified(this, destination)

    for name, callback in {"saveLayerImagePng": png_storage, "saveLayerImagePngOctet": png_octet,
                           "saveLayerImageTlg5": tlg_storage, "getCropRect": crop, "getDiffRect": compare,
                           "getDiffPixel": compare_pixels, "oozeColor": ooze_color,
                           "copyBlueToAlpha": copy_blue_to_alpha}.items():
        context.method("Layer." + name, callback)

    return lambda: not running


class _SaveCancelled(Exception):
    pass


def _save_png_rows(output, pixels, level, chunks, cancelled):
    def check_cancelled():
        if cancelled.is_set():
            raise _SaveCancelled

    check_cancelled()
    stride = pixels.width * 4
    total = (stride + 1) * pixels.height
    compressor = zlib.compressobj(level)
    output.write(b"\x89PNG\r\n\x1a\n")
    output.write(_png_chunk(b"IHDR", struct.pack(">IIBBBBB", pixels.width, pixels.height, 8, 6, 0, 0, 0)))
    for chunk in chunks:
        output.write(chunk)

    def compress(data):
        check_cancelled()
        packed = compressor.compress(data)
        if packed:
            output.write(_png_chunk(b"IDAT", packed))

    data = memoryview(pixels.data)
    buffer = bytearray()
    copied = progress = 0
    for offset in range(0, stride * pixels.height, stride):
        buffer.append(0)
        buffer.extend(data[offset:offset + stride])
        consumed = 0
        while len(buffer) - consumed >= 4096:
            compress(buffer[consumed:consumed + 4096])
            consumed += 4096
            copied += 4096
            percent = copied * 100 // total
            if progress != percent:
                progress = percent
                yield progress
        if consumed:
            del buffer[:consumed]
    compress(buffer)
    if progress < 100:
        yield 100
    check_cancelled()
    output.write(_png_chunk(b"IDAT", compressor.flush()))
    output.write(_png_chunk(b"IEND", b""))


PLUGINS = (
    PythonPlugin("layerexraster.dll", install_raster),
    PythonPlugin("layereximage.dll", install_image),
    PythonPlugin("layerexsave.dll", install_save),
)
