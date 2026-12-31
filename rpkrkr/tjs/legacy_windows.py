"""State and TJS bindings for KiriKiri 2's built-in auxiliary windows."""

import re
from dataclasses import dataclass
from itertools import count
from weakref import WeakValueDictionary

from .interp import GlobalProperty, NativeClass, NativeFunction, TjsRuntimeError, to_bool, to_int, to_str


def legacy_integer(value):
    if value is not None and not isinstance(value, (int, float, str)):
        raise TjsRuntimeError("Cannot convert the value to an Integer")
    return ((to_int(value) + 0x80000000) & 0xffffffff) - 0x80000000


def legacy_string(value):
    if isinstance(value, bytes):
        raise TjsRuntimeError("Cannot convert an Octet to a String")
    return to_str(value).partition("\0")[0]


def _boolean(value):
    return int(isinstance(value, bytes) or to_bool(value))


def _text(value):
    return re.sub(r"(?<!\r)\n", "\r\n", legacy_string(value))


def _rounded_ratio(number, numerator, denominator):
    return (number * numerator + denominator // 2) // denominator


@dataclass(frozen=True)
class WindowScrollbars:
    width: int
    height: int
    content_width: int
    content_height: int
    horizontal: bool
    vertical: bool
    thickness: int

    @classmethod
    def for_extent(cls, width, height, content_width, content_height, thickness=14):
        horizontal, vertical = content_width > width, content_height > height
        if not (horizontal or vertical) or min(width, height) <= thickness:
            return None
        # One scrollbar can make the other axis overflow.
        horizontal = horizontal or content_width > width - thickness * vertical
        vertical = vertical or content_height > height - thickness * horizontal
        return cls(width - thickness * vertical, height - thickness * horizontal,
                   content_width, content_height, horizontal, vertical, thickness)

    def limit(self, axis):
        if axis == 0:
            return max(0, self.content_width - self.width) if self.horizontal else 0
        return max(0, self.content_height - self.height) if self.vertical else 0

    def clamp(self, position):
        return tuple(max(0, min(self.limit(axis), round(value))) for axis, value in enumerate(position))

    def thumb(self, axis, position):
        track = (self.width, self.height)[axis]
        limit = self.limit(axis)
        length = min(track, max(self.thickness, round(track * track / (track + limit))))
        start = round(position * (track - length) / limit) if limit else 0
        return start, length

    def from_thumb(self, axis, start):
        track = (self.width, self.height)[axis]
        travel = track - self.thumb(axis, 0)[1]
        limit = self.limit(axis)
        return max(0, min(limit, round(start * limit / travel))) if travel else 0


@dataclass
class PadState:
    serial: int
    title: str = "Pad"
    text: str = ""
    text_revision: int = 0
    fileName: str = ""
    statusText: str = ""
    visible: int = 0
    readOnly: int = 0
    wordWrap: int = 0
    showStatusBar: int = 1
    showScrollBars: int = 3
    borderStyle: int = 2
    color: int = 0x000080
    fontColor: int = 0xffffff
    fontFace: str = "ＭＳ 明朝"
    fontHeight: int = 12
    fontBold: int = 0
    fontItalic: int = 0
    fontUnderline: int = 0
    fontStrikeOut: int = 0
    opacity: int = 255
    width: int = 538
    height: int = 352
    left: int = 74
    top: int = 278


class LegacyWindows:
    """One instance per runtime, with weak references to script-owned Pads."""

    def __init__(self, changed=None):
        self._changed = changed
        self._numbers = count(1)
        self._pads = WeakValueDictionary()
        self._visible = {"console": 0, "controller": 0}
        self.debug_enabled = True
        self.console_input = ""
        self.console_revision = 0
        self.console_rect = None
        self.get_log = lambda: ""
        self.evaluate = None

    def changed(self):
        if self._changed is not None:
            self._changed()

    def add_pad(self, obj):
        pad = PadState(next(self._numbers))
        self._pads[pad.serial] = obj
        return pad

    def get_pad(self, serial):
        obj = self._pads.get(serial)
        if obj is not None and not obj.invalid:
            return obj.get("_legacy_pad")

    def visible_pads(self):
        return tuple(pad for serial in tuple(self._pads) if (pad := self.get_pad(serial)) and pad.visible)

    def remove_pad(self, obj):
        pad = obj.get("_legacy_pad")
        if pad is not None:
            self._pads.pop(pad.serial, None)
            if pad.visible:
                self.changed()

    def close_pad(self, serial):
        pad = self.get_pad(serial)
        if pad is not None and pad.visible:
            obj = self._pads.get(serial)
            request = obj.get("_pad_close_request") if obj is not None else None
            if request is not None and request(obj):
                return
            pad.visible = 0
            self.changed()

    def set_console_rect(self, rect):
        if rect != self.console_rect:
            self.console_rect = rect
            self.changed()

    def edit_pad(self, serial, text):
        pad = self.get_pad(serial)
        if pad is not None and pad.visible and not pad.readOnly:
            pad.text = _text(text)

    def move_pad(self, serial, left, top):
        pad = self.get_pad(serial)
        if pad is not None and pad.visible and (left, top) != (pad.left, pad.top):
            pad.left, pad.top = left, top
            self.changed()

    def debug_visible(self, name):
        return self._visible[name]

    def set_debug_visible(self, name, visible):
        visible = int(bool(visible))
        if visible != self._visible[name]:
            self._visible[name] = visible
            self.changed()

    def toggle_debug(self, name):
        if self.debug_enabled:
            self.set_debug_visible(name, not self.debug_visible(name))

    def log_changed(self):
        if self._visible["console"]:
            self.changed()

    def submit_console(self):
        source = self.console_input
        if source and self.evaluate is not None:
            self.console_input = ""
            self.console_revision += 1
            self.evaluate(source)
            self.changed()


def make_pad_class(windows, actual_color, minimum_width):
    cls = NativeClass("Pad", strict_member_reads=True)

    def ctor(this, args):
        if this.get("_legacy_pad") is None:
            this.set("_legacy_pad", windows.add_pad(this))
            this._native_invalidate = windows.remove_pad

    cls.methods["Pad"] = NativeFunction("Pad", ctor)
    cls.methods["finalize"] = NativeFunction("finalize", lambda t, a: None)

    def state(this):
        pad = this.get("_legacy_pad")
        if not isinstance(pad, PadState):
            raise TjsRuntimeError("Invalid Pad instance")
        return pad

    def get(this, args, name):
        pad = state(this)
        if name == "fontSize":
            return _rounded_ratio(pad.fontHeight, 72, 96)
        if name == "fontColor":
            # The KiriKiri 2 getter reads the memo background color.
            return pad.color
        return getattr(pad, name)

    def set_(this, args, name, convert):
        pad = state(this)
        value = convert(args[0])
        if name == "width":
            value = max(minimum_width(), value)
        if name == "fontSize":
            name, value = "fontHeight", _rounded_ratio(value, 96, 72)
        if value != getattr(pad, name):
            was_visible = pad.visible
            setattr(pad, name, value)
            if name == "text":
                pad.text_revision += 1
            if was_visible or pad.visible:
                windows.changed()

    boolean = ("visible", "readOnly", "wordWrap", "fontBold", "fontItalic", "fontUnderline",
               "fontStrikeOut", "showStatusBar")
    strings = ("title", "fileName", "statusText", "fontFace")
    integers = ("left", "top", "showScrollBars", "borderStyle")
    conversions = {
        **dict.fromkeys(boolean, _boolean),
        **dict.fromkeys(strings, legacy_string),
        **dict.fromkeys(integers, legacy_integer),
        "text": _text,
        "width": legacy_integer,
        "height": lambda v: max(100, legacy_integer(v)),
        "opacity": lambda v: max(0, min(255, legacy_integer(v))),
        "fontSize": lambda v: abs(legacy_integer(v)),
        "fontHeight": lambda v: abs(legacy_integer(v)),
        "color": lambda v: actual_color(legacy_integer(v) & 0xffffffff),
        "fontColor": lambda v: actual_color(legacy_integer(v) & 0xffffffff),
    }
    for name, convert in conversions.items():
        cls.properties[name] = (
            NativeFunction("(getter)", lambda t, a, n=name: get(t, a, n)),
            NativeFunction("(setter)", lambda t, a, n=name, c=convert: set_(t, a, n, c)),
        )
    return cls


def add_debug_windows(debug, windows):
    class DebugFormClass(NativeClass):
        def call(self, interp, this, args):
            raise TjsRuntimeError(interp.messages.get("TJSNotImplemented", "Method is not implemented"))

    for name in ("console", "controller"):
        class_name = name.capitalize()
        form = DebugFormClass(class_name)
        form.methods[class_name] = NativeFunction(class_name, lambda t, a: None)
        form.methods["finalize"] = NativeFunction("finalize", lambda t, a: None)
        form.static_properties["visible"] = GlobalProperty(
            NativeFunction("(getter)", lambda t, a, n=name: windows.debug_visible(n)),
            NativeFunction("(setter)", lambda t, a, n=name: windows.set_debug_visible(n, _boolean(a[0]))),
        )
        debug.static_properties[name] = GlobalProperty(
            NativeFunction("(getter)", lambda t, a, value=form: value), None,
        )
