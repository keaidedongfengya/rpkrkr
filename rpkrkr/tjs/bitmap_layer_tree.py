"""KRKRZ's offscreen layer owner and its synthetic input dispatch."""

from itertools import count

from .interp import NULL, NativeClass, NativeFunction, TjsObject, TjsRuntimeError, to_bool, to_int, to_num

_tree_handles = count(1)


def bitmap_layer_tree(owner):
    return owner.props.get("_bitmap_layer_tree") if isinstance(owner, TjsObject) else None


def _int32(value):
    return ((int(_number(value, to_int)) + 0x80000000) & 0xffffffff) - 0x80000000


def _real(value):
    return float(_number(value, to_num))


def _number(value, convert):
    if value is not None and not isinstance(value, (int, float, str)):
        raise TjsRuntimeError("Cannot convert input to a number")
    return convert(value)


def primary_layer_offset(layer):
    x = y = 0
    while isinstance(parent := layer.get("parent"), TjsObject) and parent is not NULL:
        x += to_int(layer.get("left"))
        y += to_int(layer.get("top"))
        layer = parent
    return x, y


def active_layer_cursor(layer):
    while isinstance(layer, TjsObject) and layer is not NULL:
        cursor = layer.get("_cursor")
        if cursor:
            return cursor
        layer = layer.get("parent")
    return 0


class BitmapLayerTree:
    def __init__(self, interp, backend, owner):
        self.interp = interp
        self.backend = backend
        self.owner = owner
        self.handle = next(_tree_handles)
        self.bitmap = interp.construct(interp.get_global("Bitmap"), [])
        self.roots = []
        self.destination_size = (0, 0)
        self.position = (-1, -1)
        self.hover = None
        self.capture = None
        self.capture_released = False
        self.touch_capture = {}
        self.pending_touch = None
        self.updating_hover = False

    @property
    def primary(self):
        return self.roots[0] if self.roots else None

    def unregister(self, layer):
        if self.capture is layer:
            self.release_capture()
        if self.hover is layer:
            self.hover = None
        for contact, target in tuple(self.touch_capture.items()):
            if target is layer:
                del self.touch_capture[contact]
        if self.owner.get("focusedLayer") is layer:
            self.backend.focus_layer(NULL, window=self.owner)
        if layer in self.roots:
            self.roots.remove(layer)

    def emit(self, target, event, args=()):
        if target in (None, NULL) or target.invalid or self.owner.invalid:
            return
        system = self.interp.get_global("System")
        if system is not None and to_bool(system.get("eventDisabled")):
            return
        callback = self.interp.get_member(target, event)
        if hasattr(callback, "call"):
            callback.call(self.interp, target, args)

    def notify(self, event, *args):
        self.emit(self.owner, event, args)

    def resize_bitmap(self, size):
        if self.bitmap.invalid:
            return
        pixels = self.bitmap.get("_pixels")
        if (pixels.width, pixels.height) != size:
            self.bitmap.set("_pixels", pixels.resized(*size))

    def resize(self, layer):
        if layer is self.primary:
            size = layer.get("width"), layer.get("height")
            self.resize_bitmap(size)
            self.notify("onResizeLayer", *size)
            self.destination_size = size

    def from_primary(self, x, y):
        root = self.primary
        width, height = root.get("width"), root.get("height")
        dw, dh = self.destination_size
        return (int(x * dw / width) if width else 0, int(y * dh / height) if height else 0)

    def to_primary(self, x, y, *, touch=False):
        root = self.primary
        width, height = root.get("width"), root.get("height")
        dw, dh = self.destination_size
        if touch:
            return (x * dw / width if width else 0.0, y * dh / height if height else 0.0)
        return (int(x * width / dw) if dw else 0, int(y * height / dh) if dh else 0)

    def cursor(self):
        args = [0, 0]
        self.emit(self.owner, "onGetCursorPos", args)
        return self.to_primary(*map(to_int, args))

    def move_cursor(self, x, y):
        self.notify("onSetCursorPos", *self.from_primary(x, y))

    def attention_changed(self):
        layer = self.owner.get("focusedLayer")
        while layer not in (None, NULL) and not layer.invalid:
            if layer.get("useAttention"):
                x, y = primary_layer_offset(layer)
                point = self.from_primary(x + layer.get("attentionLeft"), y + layer.get("attentionTop"))
                self.notify("onSetAttentionPoint", self.owner, *point)
                return
            layer = layer.get("parent")
        self.notify("onDisableAttentionPoint")

    def ime_changed(self):
        layer = self.owner.get("focusedLayer")
        if layer is NULL:
            self.notify("onResetImeMode")
        else:
            self.notify("onSetImeMode", layer.get("imeMode"))

    def hit(self, x, y):
        root = self.primary
        if root is None or root.invalid:
            return None
        hit = self.interp.get_member(root, "getLayerAt").call(self.interp, root, [int(x), int(y)])
        return None if hit is NULL or hit.invalid else hit

    def update_hint(self, layer):
        if layer is None:
            self.notify("onSetHintText", NULL, "")
        elif not layer.get("ignoreHintSensing"):
            source = layer
            while source.get("showParentHint") and source.get("parent") not in (None, NULL):
                source = source.get("parent")
            self.notify("onSetHintText", layer, source.get("hint"))

    def release_capture(self):
        self.capture_released = True
        if self.capture is not None:
            self.capture = None
            self.notify("onReleaseMouseCapture")

    def release_touch(self, contact=None):
        if contact is None:
            self.touch_capture.clear()
        else:
            self.touch_capture.pop(contact, None)
        if contact is None or self.pending_touch == contact:
            self.pending_touch = None

    def emit_local(self, layer, event, x, y, *args):
        if layer is not None and not layer.invalid:
            dx, dy = primary_layer_offset(layer)
            self.emit(layer, event, [x - dx, y - dy, *args])

    def mouse_move(self, x, y, shift):
        moved = self.position != (x, y)
        self.position = x, y
        target = self.capture or self.hit(x, y)
        if self.hover is not target:
            self.emit(self.hover, "onMouseLeave")
            target = self.capture or self.hit(x, y)
            if target is not None:
                self.updating_hover = True
                try:
                    self.emit(target, "onMouseEnter")
                    current = self.capture or self.hit(x, y)
                    if current is not target:
                        self.emit(target, "onMouseLeave")
                        target = current
                        self.emit(target, "onMouseEnter")
                    if target is not None:
                        self.notify("onSetMouseCursor", active_layer_cursor(target))
                        self.update_hint(target)
                finally:
                    self.updating_hover = False
            if target is None:
                self.notify("onSetMouseCursor", 0)
                self.update_hint(None)
            self.hover = target
        if moved:
            self.emit_local(target, "onMouseMove", x, y, shift)

    def mouse_button(self, name, x, y, button, shift):
        down = name == "onMouseDown"
        if down:
            self.mouse_move(x, y, shift)
        target = self.capture or self.hit(x, y)
        if target is None:
            if down:
                self.release_capture()
            return
        if down:
            self.capture_released = False
        self.emit_local(target, name, x, y, button, shift)
        if down:
            released = self.capture_released
            if target is not self.capture:
                self.release_capture()
                if not released and not target.invalid:
                    self.capture = target
            self.update_hint(None)
        elif not shift & 0x78:
            self.release_capture()
            self.mouse_move(x, y, shift)

    def touch(self, name, x, y, cx, cy, contact):
        contact &= 0xffffffff
        if name == "onTouchDown":
            self.release_touch(contact)
        target = self.touch_capture.get(contact) or self.hit(x, y)
        if target is None:
            return
        if name == "onTouchDown":
            self.pending_touch = contact
        try:
            self.emit_local(target, name, x, y, cx, cy, contact)
            if name == "onTouchDown" and self.pending_touch == contact and not target.invalid:
                self.touch_capture[contact] = target
        finally:
            if self.pending_touch == contact:
                self.pending_touch = None
            if name == "onTouchUp":
                self.release_touch(contact)

    def dispatch(self, name, args):
        if self.primary is None:
            return
        event = "on" + name
        if name in ("Click", "DoubleClick", "MouseDown", "MouseUp", "MouseMove"):
            x, y = self.to_primary(*args[:2])
            if name in ("MouseDown", "MouseUp"):
                self.mouse_button(event, x, y, *args[2:])
            elif name == "MouseMove":
                self.mouse_move(x, y, args[2])
            else:
                target = self.hit(x, y)
                if name == "DoubleClick" or target is self.capture:
                    self.emit_local(target, event, x, y)
        elif name in ("TouchDown", "TouchMove", "TouchUp"):
            self.touch(event, *self.to_primary(*args[:2], touch=True), *args[2:])
        elif name == "ReleaseCapture":
            self.release_capture()
        elif name == "MouseOutOfWindow":
            if self.capture is None:
                self.mouse_move(-1, -1, 0)
        elif name == "RecheckInputState":
            self.mouse_move(*self.position, 0)
        elif name != "DisplayRotate":
            target = self.owner.get("focusedLayer")
            if name == "MouseWheel":
                args = (*args[:2], *self.to_primary(*args[2:]))
            elif name.startswith("Key"):
                if name == "KeyPress":
                    key = args[0] & 0xffff
                    args = (chr(key) if key else "",)
                if target is NULL and name == "KeyDown":
                    key, shift = args
                    if key in (9, 39, 40) and not shift & 7:
                        self.backend.move_focus(self.owner, True)
                    elif key in (37, 38) or key == 9 and shift & 7 == 1:
                        self.backend.move_focus(self.owner, False)
                args = (*args, 1)
            self.emit(target, event, args)


def make_bitmap_layer_tree_owner_class(interp, backend):
    cls = NativeClass("BitmapLayerTreeOwner")

    def ctor(owner, args):
        owner.set("_bitmap_layer_tree", BitmapLayerTree(interp, backend, owner))
        owner.set("focusedLayer", NULL)
        owner._native_invalidate = invalidate

    def invalidate(owner):
        tree = bitmap_layer_tree(owner)
        interp.invalidate(tree.bitmap)
        tree.capture = tree.hover = None
        tree.touch_capture.clear()

    def primary_layer(owner, args):
        layer = bitmap_layer_tree(owner).primary
        if layer is None:
            raise TjsRuntimeError("No primary layer")
        return layer

    def set_focus(owner, args):
        layer = args[0]
        if layer not in (None, NULL):
            if not interp.binop("T_INSTANCEOF", layer, interp.get_global("Layer")) or layer.invalid:
                raise TjsRuntimeError("Expected a valid Layer or null")
        backend.focus_layer(NULL if layer is None else layer, window=owner)

    def fire(owner, args, name, signature):
        count = len(signature)
        if len(args) < count:
            raise TjsRuntimeError("BitmapLayerTreeOwner.fire%s requires %d arguments" % (name, count))
        if name == "MouseMove" and len(args) >= 4:
            args = [args[0], args[1], args[3]]
        bitmap_layer_tree(owner).dispatch(name, tuple(convert(arg) for convert, arg in zip(signature, args)))

    cls.methods[cls.name] = NativeFunction(cls.name, ctor)
    for name, signature in {
        "Click": "ii", "DoubleClick": "ii", "MouseDown": "iiii", "MouseUp": "iiii",
        "MouseMove": "iii", "MouseWheel": "iiii", "ReleaseCapture": "", "MouseOutOfWindow": "",
        "TouchDown": "rrrri", "TouchMove": "rrrri", "TouchUp": "rrrri",
        "TouchScaling": "rrrri", "TouchRotate": "rrrrri", "MultiTouch": "",
        "KeyDown": "ii", "KeyUp": "ii", "KeyPress": "i", "DisplayRotate": "iiiii", "RecheckInputState": "",
    }.items():
        method = "fire" + name
        converters = tuple(_real if kind == "r" else _int32 for kind in signature)
        cls.methods[method] = NativeFunction(method, lambda t, a, n=name, s=converters: fire(t, a, n, s))

    def default_callback(owner, args):
        return None

    for name in ("finalize", "onSetMouseCursor", "onGetCursorPos", "onSetCursorPos", "onReleaseMouseCapture",
                 "onSetHintText", "onResizeLayer", "onChangeLayerImage", "onSetAttentionPoint",
                 "onDisableAttentionPoint", "onSetImeMode", "onResetImeMode"):
        cls.methods[name] = NativeFunction(name, default_callback)

    for name, getter in {
        "primaryLayer": primary_layer,
        "bitmap": lambda t, a: bitmap_layer_tree(t).bitmap,
        "width": lambda t, a: bitmap_layer_tree(t).bitmap.get("_pixels").width,
        "height": lambda t, a: bitmap_layer_tree(t).bitmap.get("_pixels").height,
        "focusedLayer": lambda t, a: t.props["focusedLayer"],
        "layerTreeOwnerInterface": lambda t, a: bitmap_layer_tree(t).handle,
    }.items():
        setter = NativeFunction("setFocusedLayer", set_focus) if name == "focusedLayer" else None
        cls.properties[name] = (NativeFunction("get" + name[0].upper() + name[1:], getter), setter)
    return cls
