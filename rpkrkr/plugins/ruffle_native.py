"""Host the bundled Ruffle Web player in a native window or view."""

from base64 import b64encode
import json
from pathlib import Path

from .tjs import to_bool, to_int


def _bounds(context, owner):
    width, height, sx, sy, x0, y0 = context.video_viewport(owner)
    x, y, w, h = (to_int(owner.get(name)) for name in ("left", "top", "width", "height"))
    return (round(x0 + x * sx), round(y0 + y * sy), round(w * sx), round(h * sy),
            width, height, to_bool(owner.get("visible")))


class NativePlayer:
    def __init__(self, context, host, data, filename, params):
        self.context = context
        self.host = host(json.dumps([b64encode(data).decode("ascii"), filename, params]))
        self.bounds = None

    def play(self):
        self.host.play(True)

    def stop(self):
        self.host.play(False)

    def poll(self, owner):
        bounds = _bounds(self.context, owner)
        if self.bounds != bounds:
            self.host.position(*bounds)
            self.bounds = bounds
        events = []
        while event := self.host.poll():
            events.append(json.loads(event))
        return events

    def close(self):
        self.host.close()


def android_player():
    try:
        from jnius import autoclass, JavaException
    except ImportError:
        return None
    try:
        host = autoclass("org.renpy.android.RuffleOverlay")
        if host.available():
            return host
    except (JavaException, RuntimeError):
        return None
    return None


def ios_player(gamedir):
    if not gamedir:
        return None
    assets = Path(gamedir) / "rpkrkr_ruffle" / "web"
    if not (assets / "native.html").is_file():
        return None
    try:
        from pyobjus import autoclass, objc_str
        bridge = autoclass("RPKRRuffle")
    except (ImportError, RuntimeError, ValueError):
        return None

    class IOSHost:
        def __init__(self, arguments):
            self.host = bridge.alloc().initWithAssets_arguments_(objc_str(str(assets)), objc_str(arguments))

        def play(self, value):
            self.host.play_(value)

        def position(self, *bounds):
            self.host.positionX_y_width_height_viewportWidth_viewportHeight_visible_(*bounds)

        def poll(self):
            text = self.host.poll().UTF8String()
            return text.decode("utf-8") if isinstance(text, bytes) else text

        def close(self):
            self.host.close()

    return IOSHost
