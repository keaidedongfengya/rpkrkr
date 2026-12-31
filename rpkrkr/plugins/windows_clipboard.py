"""Windows clipboardEx formats and change notifications."""

import ctypes as C
import math
import struct
from ctypes import wintypes as W

from ..tjs.layer_pixels import LayerPixels
from ..tjs.window_host import WINDOW_ATTACH, WINDOW_DETACH, _bind
from .legacy_parsers import require
from .tjs import NULL, TjsArray, TjsObject, TjsRuntimeError, parse_text_structure, to_bool, to_int, to_str


_CF_TEXT, _CF_DIB, _CF_UNICODETEXT = 1, 8, 13
_WM_CLIPBOARDUPDATE = 0x031d


def _wide(text):
    return (text.split("\0", 1)[0] + "\0").encode("utf-16-le", "surrogatepass")


def _read_wide(raw):
    return raw[:len(raw) & ~1].decode("utf-16-le", "surrogatepass").split("\0", 1)[0]


def _tjs_payload(value):
    if not isinstance(value, TjsObject) or value is NULL or not all(value.has(key) for key in ("type", "body")):
        raise TjsRuntimeError("Clipboard TJS data requires type and body fields")
    active = set()

    def quote(text):
        text = text.split("\0", 1)[0].replace("\\", "\\\\").replace('"', '\\"')
        return '"' + text.replace("\r", "\\r").replace("\n", "\\n") + '"'

    def literal(item):
        if item is None:
            return "void"
        if item is NULL or id(item) in active:
            return "null"
        if isinstance(item, int):
            return "int " + str(int(item))
        if isinstance(item, float):
            if math.isnan(item):
                return "real NaN"
            if math.isinf(item):
                return "real " + ("-" if item < 0 else "") + "Infinity"
            return "real " + repr(item)
        if isinstance(item, str):
            return quote(item)
        if isinstance(item, bytes):
            return "<% " + item.hex(" ") + " %>"
        if isinstance(item, TjsObject):
            active.add(id(item))
            try:
                if isinstance(item, TjsArray):
                    return "[" + ",".join(map(literal, item.items)) + "]"
                return "%[" + ",".join(quote(key) + "=>" + literal(child)
                                       for key, child in item.props.items()) + "]"
            finally:
                active.remove(id(item))
        return "void"

    try:
        return _wide(literal(value))
    except RecursionError as error:
        raise TjsRuntimeError("Clipboard TJS data is nested too deeply") from error


def _swap_rb(data):
    data[0::4], data[2::4] = data[2::4], data[0::4]
    return data


def _read_layer(raw):
    if len(raw) >= 8:
        width, height = struct.unpack_from("<ii", raw)
        if width > 0 and height > 0 and width * height <= min(16_777_216, (len(raw) - 8) // 4):
            return LayerPixels(width, height, _swap_rb(bytearray(raw[8:8 + width * height * 4])))
    return None


def _read_dib(raw):
    if len(raw) < 40:
        return None
    size, width, height, planes, bits, compression, compressed_size, _, _, colors = struct.unpack_from("<IiiHHIIiiI", raw)
    if size < 40 or planes != 1 or width < 1 or height == 0 or width * abs(height) > 16_777_216:
        return None
    if bits not in (1, 4, 8, 16, 24, 32) or compression not in (0, 1, 2, 3):
        return None
    stride = ((width * bits + 31) // 32) * 4
    offset = size + (12 if size == 40 and compression == 3 else 0) + 4 * (colors or (1 << bits if bits <= 8 else 0))
    data_size = compressed_size if compression in (1, 2) else stride * abs(height)
    if not data_size or offset + data_size > len(raw):
        return None

    gdi = C.windll.gdi32
    create_context = _bind(gdi, "CreateCompatibleDC", W.HDC, W.HDC)
    delete_context = _bind(gdi, "DeleteDC", W.BOOL, W.HDC)
    create_bitmap = _bind(gdi, "CreateDIBSection", W.HBITMAP, W.HDC, C.c_void_p, W.UINT,
                          C.POINTER(C.c_void_p), W.HANDLE, W.DWORD)
    delete_bitmap = _bind(gdi, "DeleteObject", W.BOOL, W.HGDIOBJ)
    set_dibits = _bind(gdi, "SetDIBits", C.c_int, W.HDC, W.HBITMAP, W.UINT, W.UINT,
                       C.c_void_p, C.c_void_p, W.UINT)
    header = struct.pack("<IiiHHIIiiII", 40, width, -abs(height), 1, 32, 0, 0, 0, 0, 0, 0)
    dc = create_context(None)
    if not dc:
        return None
    pixels = C.c_void_p()
    bitmap = create_bitmap(dc, header, 0, C.byref(pixels), None, 0)
    try:
        if not bitmap or set_dibits(dc, bitmap, 0, abs(height), raw[offset:offset + data_size], raw, 0) != abs(height):
            return None
        rgba = _swap_rb(bytearray(C.string_at(pixels, width * abs(height) * 4)))
        rgba[3::4] = b"\xff" * (width * abs(height))
        return LayerPixels(width, abs(height), rgba)
    finally:
        if bitmap:
            delete_bitmap(bitmap)
        delete_context(dc)


class _Clipboard:
    def __init__(self):
        user, kernel = C.windll.user32, C.windll.kernel32
        register = _bind(user, "RegisterClipboardFormatW", W.UINT, W.LPCWSTR)
        self.tjs = register("application/x-kirikiri-tjs")
        self.layer = register("application/x-kirikiri-layer")
        if not self.tjs or not self.layer:
            raise TjsRuntimeError("Cannot register KiriKiri clipboard formats")
        self.available = _bind(user, "IsClipboardFormatAvailable", W.BOOL, W.UINT)
        self.open = _bind(user, "OpenClipboard", W.BOOL, W.HWND)
        self.close = _bind(user, "CloseClipboard", W.BOOL)
        self.empty = _bind(user, "EmptyClipboard", W.BOOL)
        self.get_data = _bind(user, "GetClipboardData", W.HANDLE, W.UINT)
        self.set_data = _bind(user, "SetClipboardData", W.HANDLE, W.UINT, W.HANDLE)
        self.add_listener = _bind(user, "AddClipboardFormatListener", W.BOOL, W.HWND)
        self.remove_listener = _bind(user, "RemoveClipboardFormatListener", W.BOOL, W.HWND)
        self.allocate = _bind(kernel, "GlobalAlloc", W.HANDLE, W.UINT, C.c_size_t)
        self.free = _bind(kernel, "GlobalFree", W.HANDLE, W.HANDLE)
        self.lock = _bind(kernel, "GlobalLock", C.c_void_p, W.HANDLE)
        self.unlock = _bind(kernel, "GlobalUnlock", W.BOOL, W.HANDLE)
        self.size = _bind(kernel, "GlobalSize", C.c_size_t, W.HANDLE)

    def read(self, *formats):
        if not self.open(None):
            return None, None
        try:
            for fmt in formats:
                handle = self.get_data(fmt)
                if handle:
                    size = self.size(handle)
                    pointer = self.lock(handle) if 0 < size <= 128 * 1024 * 1024 else None
                    if pointer:
                        try:
                            return fmt, C.string_at(pointer, size)
                        finally:
                            self.unlock(handle)
            return None, None
        finally:
            self.close()

    def write(self, hwnd, formats):
        pending = {}
        try:
            for fmt, raw in formats.items():
                handle = self.allocate(2, len(raw))  # GMEM_MOVEABLE
                if not handle:
                    raise TjsRuntimeError("Cannot allocate clipboard data")
                pending[fmt] = handle
                pointer = self.lock(handle)
                if not pointer:
                    raise TjsRuntimeError("Cannot lock clipboard data")
                try:
                    C.memmove(pointer, raw, len(raw))
                finally:
                    self.unlock(handle)
            if not hwnd or not self.open(hwnd):
                raise TjsRuntimeError("Cannot open the Windows clipboard for writing")
            try:
                if not self.empty():
                    raise TjsRuntimeError("Cannot clear the Windows clipboard")
                for fmt, handle in tuple(pending.items()):
                    if not self.set_data(fmt, handle):
                        raise TjsRuntimeError("Cannot publish a Windows clipboard format")
                    del pending[fmt]  # Windows owns the handle after a successful call.
            finally:
                self.close()
        finally:
            for handle in pending.values():
                self.free(handle)


def install(context):
    clipboard = _Clipboard()
    tjs = context.tjs
    get_hwnd = getattr(context.storage, "get_window_hwnd", lambda: 0)
    watched = None
    listener = 0

    def unlisten():
        nonlocal listener
        if listener:
            clipboard.remove_listener(listener)
            listener = 0

    def listen():
        nonlocal listener
        hwnd = get_hwnd()
        if hwnd and hwnd != listener:
            unlisten()
            if not clipboard.add_listener(hwnd):
                raise TjsRuntimeError("Cannot listen for Windows clipboard changes")
            listener = hwnd

    def receive(message, wparam, lparam, userdata):
        if watched is None:
            return None
        if message == WINDOW_DETACH:
            unlisten()
        elif message == WINDOW_ATTACH:
            listen()
        elif message == _WM_CLIPBOARDUPDATE:
            callback = tjs.get_member(watched, "onDrawClipboard")
            if callback is not None:
                tjs.call_function(callback, watched, [])
        return None

    token = context.window_message_receiver(receive)

    def disable():
        nonlocal watched
        unlisten()
        if watched is not None:
            context.detach_window_message_receiver(watched, token)
            watched = None

    def set_watch(this, args):
        nonlocal watched
        enabled = to_bool(args[0])
        if enabled == bool(this.get("_clipboard_watch")):
            return
        if this is context.main_window():
            if enabled:
                disable()
                watched = this
                try:
                    listen()
                    register = tjs.get_member(this, "registerMessageReceiver")
                    tjs.call_function(register, this, [0, token, 0])
                except Exception:
                    disable()
                    raise
            else:
                disable()
        this.set("_clipboard_watch", enabled)

    def has_format(next_call, this, args):
        require(args, 1, "Clipboard.hasFormat")
        formats = {1: (_CF_TEXT, _CF_UNICODETEXT), 2: (_CF_DIB, clipboard.layer), 3: (clipboard.tjs,)}
        return int(any(clipboard.available(fmt) for fmt in formats.get(to_int(args[0]), ())))

    def get_tjs(this, args):
        _, raw = clipboard.read(clipboard.tjs)
        if raw is None:
            return None
        try:
            return parse_text_structure(_read_wide(raw), "Clipboard.asTJS",
                                        allow_legacy_dictionary=True, numeric_casts=True)[0]
        except RecursionError as error:
            raise TjsRuntimeError("Clipboard TJS data is nested too deeply") from error

    def set_tjs(this, args):
        clipboard.write(get_hwnd(), {clipboard.tjs: _tjs_payload(args[0])})

    def layer_pixels(layer):
        if not tjs.is_instance(layer, "Layer"):
            raise TjsRuntimeError("A Layer is required")
        return context.layer_pixels(layer)

    def image_formats(layer):
        pixels = layer_pixels(layer)
        pixels.sync_native()
        raw = struct.pack("<ii", pixels.width, pixels.height) + _swap_rb(bytearray(pixels.data))
        return {_CF_DIB: pixels.bmp(24)[14:], clipboard.layer: raw}

    def set_bitmap(this, args):
        require(args, 1, "Clipboard.setAsBitmap")
        clipboard.write(get_hwnd(), image_formats(args[0]))

    def get_bitmap(this, args):
        require(args, 1, "Clipboard.getAsBitmap")
        fmt, raw = clipboard.read(clipboard.layer, _CF_DIB)
        if raw is None:
            return 0
        pixels = _read_layer(raw) if fmt == clipboard.layer else _read_dib(raw)
        if pixels is None:
            return 0
        layer = args[0]
        layer_pixels(layer)
        size = [pixels.width, pixels.height]
        for method in ("setImageSize", "setSize"):
            tjs.call_function(tjs.get_member(layer, method), layer, size)
        context.layer_commit_pixels(layer, pixels)
        return 1

    def set_multiple(this, args):
        require(args, 1, "Clipboard.setMultipleData")
        data = args[0]
        if not isinstance(data, TjsObject) or data is NULL:
            raise TjsRuntimeError("Clipboard.setMultipleData requires a dictionary")
        formats = {}
        if data.has("text"):
            text = to_str(tjs.get_member(data, "text")).split("\0", 1)[0]
            formats.update({_CF_TEXT: text.encode("mbcs", "replace") + b"\0", _CF_UNICODETEXT: _wide(text)})
        if data.has("layer"):
            formats.update(image_formats(tjs.get_member(data, "layer")))
        if data.has("tjs"):
            formats[clipboard.tjs] = _tjs_payload(tjs.get_member(data, "tjs"))
        if not formats:
            raise TjsRuntimeError("Clipboard.setMultipleData requires a supported format")
        clipboard.write(get_hwnd(), formats)

    def uninstall():
        disable()
        for window in context.windows():
            window.delete("_clipboard_watch")

    context.export("cbfBitmap", 2)
    context.export("cbfTJS", 3)
    context.intercept("Clipboard.hasFormat", has_format)
    context.property("Clipboard.asTJS", get_tjs, set_tjs, static=True)
    context.property("Window.clipboardWatchEnabled", lambda this, args: int(bool(this.get("_clipboard_watch"))), set_watch)
    context.method("Clipboard.getAsBitmap", get_bitmap, static=True)
    context.method("Clipboard.setAsBitmap", set_bitmap, static=True)
    context.method("Clipboard.setMultipleData", set_multiple, static=True)
    return uninstall
