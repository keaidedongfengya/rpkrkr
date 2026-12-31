"""Render Ruffle offscreen in Chromium and hand its frames to Ren'Py."""

from base64 import b64decode, b64encode
from itertools import count
import json
import os
from pathlib import Path
import platform
from queue import Empty, SimpleQueue
from shutil import which
from subprocess import DEVNULL, PIPE, Popen, TimeoutExpired
from tempfile import TemporaryDirectory
from threading import Event, Thread
from urllib.parse import urlsplit

from .ruffle_native import _bounds


_ORIGIN = "https://rpkrkr-ruffle.invalid"
_PAGE = _ORIGIN + "/native.html"
_MIME = {".html": "text/html", ".js": "text/javascript", ".wasm": "application/wasm"}


def _launch(executable, profile):
    # Chromium uses descriptors 3 and 4 for its private DevTools pipe. Set
    # them in the child shell before exec, outside the threaded Ren'Py process.
    return Popen(
        ["/bin/sh", "-c", 'exec 3<&0 4>&1; exec "$@" </dev/null >/dev/null', "ruffle-chromium",
         executable, "--headless", "--remote-debugging-pipe", "--no-first-run",
         "--disable-background-networking", "--disable-dev-shm-usage",
         "--autoplay-policy=no-user-gesture-required", "--enable-unsafe-swiftshader",
         "--user-data-dir=" + profile, "about:blank"],
        stdin=PIPE, stdout=PIPE, stderr=DEVNULL, start_new_session=True,
    )


class _Browser:
    def __init__(self, executable, assets, launch=None):
        self.assets = assets
        self.events = SimpleQueue()
        self.outgoing = SimpleQueue()
        self.replies = {}
        self.ids = count(1)
        self.page_loaded = Event()
        self.closed = Event()
        self.frame = None
        self.ready = False
        self.profile = TemporaryDirectory(prefix="rpkrkr-ruffle-linux-")
        self.process = None
        self.session = None
        try:
            self.process = (launch or _launch)(executable, self.profile.name)
            Thread(target=self._read, args=(self.process.stdout,), daemon=True).start()
            Thread(target=self._write, args=(self.process.stdin,), daemon=True).start()
            target = self.call("Target.createTarget", url="about:blank")["targetId"]
            self.session = self.call("Target.attachToTarget", targetId=target, flatten=True)["sessionId"]
            self.call("Page.enable")
            self.call("Runtime.enable")
            self.call("Runtime.addBinding", name="rpkrkrEmit")
            self.call("Page.addScriptToEvaluateOnNewDocument",
                      source="window.rpkrkrHost = {offscreen: true, emit: payload => window.rpkrkrEmit(payload)}")
            self.call("Fetch.enable", patterns=[{"urlPattern": "*"}])
            result = self.call("Page.navigate", url=_PAGE)
            if result.get("errorText") or not self.page_loaded.wait(5):
                raise OSError("Chromium could not load the Ruffle page")
            result = self.call("Runtime.evaluate", expression="typeof window.rpkrkrNative")
            if result.get("result", {}).get("value") != "object":
                raise OSError("Ruffle player script did not initialize")
        except BaseException:
            self.close()
            raise

    def send(self, method, params=None, *, reply=None, browser=False):
        if self.closed.is_set():
            raise OSError("Chromium is closed")
        identifier = next(self.ids)
        message = {"id": identifier, "method": method, "params": params or {}}
        if self.session is not None and not browser:
            message["sessionId"] = self.session
        if reply is not None:
            self.replies[identifier] = reply
        self.outgoing.put(message)
        return identifier

    def call(self, method, **params):
        reply = SimpleQueue()
        identifier = self.send(method, params, reply=reply)
        try:
            response = reply.get(timeout=5)
        except Empty as error:
            raise OSError("Chromium timed out during " + method) from error
        finally:
            self.replies.pop(identifier, None)
        if "error" in response:
            raise OSError(response["error"]["message"])
        return response.get("result", {})

    def _read(self, output):
        pending = bytearray()
        try:
            with output:
                while block := output.read1(65536):
                    parts = block.split(b"\0")
                    pending.extend(parts[0])
                    if len(parts) == 1:
                        continue
                    if pending:
                        self._receive(json.loads(pending))
                    for part in parts[1:-1]:
                        if part:
                            self._receive(json.loads(part))
                    pending = bytearray(parts[-1])
        except (OSError, ValueError, KeyError) as error:
            if not self.closed.is_set():
                self.events.put(("error", str(error)))
        finally:
            if not self.closed.is_set():
                self.events.put(("stop",))
                self.closed.set()
                self.page_loaded.set()
                for reply in self.replies.copy().values():
                    reply.put({"error": {"message": "Chromium disconnected"}})
                self.outgoing.put(None)

    def _write(self, stream):
        try:
            with stream:
                while (message := self.outgoing.get()) is not None:
                    stream.write(json.dumps(message, separators=(",", ":")).encode("utf-8") + b"\0")
                    stream.flush()
        except OSError:
            pass

    def _receive(self, message):
        if "id" in message:
            reply = self.replies.get(message["id"])
            if reply is not None:
                reply.put(message)
            return
        name, args = message.get("method"), message.get("params", {})
        if name == "Page.loadEventFired":
            self.page_loaded.set()
        elif name == "Fetch.requestPaused":
            self._asset(args)
        elif name == "Page.screencastFrame":
            self.frame = args["data"]
            self.send("Page.screencastFrameAck", {"sessionId": args["sessionId"]})
        elif name == "Runtime.bindingCalled" and args["name"] == "rpkrkrEmit":
            event = json.loads(args["payload"])
            if event == ["ready"]:
                self.ready = True
            elif (isinstance(event, list) and all(isinstance(value, str) for value in event)
                    and ((len(event) == 3 and event[0] == "command") or
                         (len(event) == 2 and event[0] == "error"))):
                self.events.put(event)

    def _asset(self, args):
        url = urlsplit(args["request"]["url"])
        name = url.path[1:]
        path = self.assets / name
        mime = _MIME.get(path.suffix)
        if (url.scheme != "https" or url.netloc != "rpkrkr-ruffle.invalid" or
                not mime or path.parent != self.assets or not path.is_file()):
            self.send("Fetch.failRequest", {"requestId": args["requestId"], "errorReason": "Aborted"})
            return
        self.send("Fetch.fulfillRequest", {
            "requestId": args["requestId"],
            "responseCode": 200,
            "responseHeaders": [{"name": "Content-Type", "value": mime}],
            "body": b64encode(path.read_bytes()).decode("ascii"),
        })

    def close(self):
        process, self.process = self.process, None
        if process is not None:
            try:
                self.send("Browser.close", browser=True)
            except OSError:
                pass
            self.closed.set()
            self.outgoing.put(None)
            try:
                process.wait(timeout=0.5)
            except TimeoutExpired:
                process.terminate()
                try:
                    process.wait(timeout=0.5)
                except TimeoutExpired:
                    process.kill()
                    process.wait()
        self.profile.cleanup()


def _chromium(root):
    override = os.environ.get("RPKRKR_CHROMIUM")
    if override:
        return which(override)
    arch = "aarch64" if platform.machine().lower() in ("aarch64", "arm64") else "x86_64"
    bundled = str(root / ("linux-" + arch) / "chromium" / "chrome-headless-shell")
    for name in (bundled, "chromium", "chromium-browser", "google-chrome-stable", "google-chrome"):
        executable = which(name)
        if executable:
            return executable
    return None


def linux_player(gamedir, context, owner):
    if not gamedir:
        return None
    root = Path(gamedir) / "rpkrkr_ruffle"
    assets = root / "web"
    executable = _chromium(root)
    if not executable or not (assets / "native.html").is_file():
        return None
    return lambda data, filename, params: _LinuxPlayer(executable, assets, context, owner, data, filename, params)


class _LinuxPlayer:
    def __init__(self, executable, assets, context, owner, data, filename, params):
        from .ruffle_surface import create_flash_canvas

        self.context = context
        self.canvas = context.flash_canvas(create_flash_canvas)
        self.geometry = None
        self.last_frame = None
        self.surface = None
        self.capturing = False
        self.browser = _Browser(executable, assets)
        try:
            self.position(_bounds(context, owner))
            args = json.dumps([b64encode(data).decode("ascii"), filename, params])
            self.browser.send("Runtime.evaluate", {"expression": "window.rpkrkrNative.open(..." + args + ")"})
            self.canvas.add(self)
        except BaseException:
            self.browser.close()
            raise

    def play(self):
        self.browser.send("Runtime.evaluate", {"expression": "window.rpkrkrNative.play(true)"})

    def stop(self):
        if not self.browser.closed.is_set():
            self.browser.send("Runtime.evaluate", {"expression": "window.rpkrkrNative.play(false)"})

    def poll(self, owner):
        geometry = _bounds(self.context, owner)
        if self.geometry != geometry:
            self.position(geometry)
        self.update_capture()
        frame = self.browser.frame
        if frame is not None and frame != self.last_frame:
            self.last_frame = frame
            self.surface = self.canvas.decode(b64decode(frame))
            if self.geometry[-1]:
                self.canvas.redraw()
        events = []
        while not self.browser.events.empty():
            events.append(self.browser.events.get_nowait())
        return events

    def position(self, geometry):
        old_size = self.geometry[2:4] if self.geometry is not None else None
        self.geometry = geometry
        w, h = geometry[2:4]
        if not self.browser.closed.is_set():
            if old_size != (w, h) and w > 0 and h > 0:
                self.browser.send("Emulation.setDeviceMetricsOverride", {
                    "width": w, "height": h, "deviceScaleFactor": 1, "mobile": False,
                })
        self.canvas.redraw()

    def update_capture(self):
        _, _, w, h, _, _, visible = self.geometry
        capture = self.browser.ready and visible and w > 0 and h > 0
        if self.capturing != capture and not self.browser.closed.is_set():
            command = "Page.startScreencast" if capture else "Page.stopScreencast"
            self.browser.send(command, {"format": "png"} if capture else None)
            self.capturing = capture

    def input(self, method, **params):
        try:
            self.browser.send("Input." + method, params)
        except OSError:
            pass

    def close(self):
        self.canvas.remove(self)
        self.browser.close()
