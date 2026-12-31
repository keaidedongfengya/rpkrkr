"""Use the self-hosted Ruffle player over the Ren'Py Web canvas."""

from base64 import b64encode
import json

from .tjs import TjsRuntimeError, to_bool, to_int
from .krflash import FLASH_UNAVAILABLE


_INSTALL = """
(() => {
    if (window.rpkrkrFlash) return;
    const overlays = new Map();
    let nextId = 1;
    window.rpkrkrFlash = {
        open(base64, filename, parameters) {
            const canvas = document.getElementById("canvas") || document.querySelector("canvas");
            const element = window.RufflePlayer.newest().createPlayer();
            if (!canvas || typeof element.ruffle !== "function") return 0;
            const api = element.ruffle(1);
            if (typeof api?.addFSCommandHandler !== "function") return 0;
            const entry = {element, api, canvas, events: [], playing: false, closed: false};
            Object.assign(element.style, {position: "fixed", display: "none", zIndex: "10"});
            canvas.parentElement.appendChild(element);
            const id = nextId++;
            overlays.set(id, entry);
            api.addFSCommandHandler((command, args) => entry.events.push(["command", command, args]));
            const data = Uint8Array.from(atob(base64), c => c.charCodeAt(0));
            api.load({data, swfFileName: filename, parameters, autoplay: "off", allowScriptAccess: true,
                      splashScreen: false}).then(() => {
                if (!entry.closed && entry.playing) api.resume();
            }).catch(error => {
                if (!entry.closed) entry.events.push(["error", String(error)]);
            });
            return id;
        },
        play(id, playing) {
            const entry = overlays.get(id);
            entry.playing = playing;
            if (playing) entry.api.resume();
            else entry.api.suspend();
        },
        update(id, x, y, width, height, vw, vh, visible) {
            const {element, canvas, events} = overlays.get(id);
            const rect = canvas.getBoundingClientRect();
            // Ren'Py centers the game at its virtual aspect ratio in the canvas.
            const scale = Math.min(rect.width / vw, rect.height / vh);
            const left = rect.left + (rect.width - vw * scale) / 2;
            const top = rect.top + (rect.height - vh * scale) / 2;
            Object.assign(element.style, {
                display: visible && scale > 0 && width > 0 && height > 0 ? "block" : "none",
                left: (left + x * scale) + "px", top: (top + y * scale) + "px",
                width: Math.max(0, width * scale) + "px", height: Math.max(0, height * scale) + "px",
            });
            return JSON.stringify(events.splice(0));
        },
        close(id) {
            const entry = overlays.get(id);
            if (!entry) return;
            overlays.delete(id);
            entry.closed = true;
            entry.api.suspend();
            entry.element.remove();
        },
    };
})()
"""


class _WebPlayer:
    def __init__(self, emscripten, context, data, filename, params):
        arguments = json.dumps([b64encode(data).decode("ascii"), filename, params])
        self.id = emscripten.run_script_int("window.rpkrkrFlash.open(..." + arguments + ")")
        if not self.id:
            raise TjsRuntimeError(FLASH_UNAVAILABLE)
        self.js, self.context = emscripten, context

    def play(self):
        self.js.run_script(f"window.rpkrkrFlash.play({self.id}, true)")

    def stop(self):
        self.js.run_script(f"window.rpkrkrFlash.play({self.id}, false)")

    def poll(self, owner):
        width, height, sx, sy, x0, y0 = self.context.video_viewport(owner)
        geometry = [to_int(owner.get(name)) for name in ("left", "top", "width", "height")]
        x, y, w, h = geometry
        arguments = json.dumps([self.id, x0 + x * sx, y0 + y * sy, w * sx, h * sy,
                                max(1, width), max(1, height), to_bool(owner.get("visible"))])
        result = self.js.run_script_string("window.rpkrkrFlash.update(..." + arguments + ")")
        return json.loads(result) if result else []

    def close(self):
        self.js.run_script(f"window.rpkrkrFlash.close({self.id})")


def web_player_factory(context):
    try:
        import emscripten
    except ImportError:
        return None
    if not emscripten.run_script_int("typeof window.RufflePlayer?.newest === 'function' ? 1 : 0"):
        return None
    emscripten.run_script(_INSTALL)
    return lambda data, filename, params: _WebPlayer(emscripten, context, data, filename, params)
