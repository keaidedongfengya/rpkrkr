"""Talk to the bundled Windows WebView2 child window."""

import ctypes as C
from ctypes import wintypes as W
import json
from pathlib import Path
from queue import Empty, SimpleQueue
from subprocess import CREATE_NO_WINDOW, DEVNULL, PIPE, Popen, TimeoutExpired
from tempfile import TemporaryDirectory
from threading import Thread

from ..tjs.window_host import _bind


class WindowsHost:
    def __init__(self, executable, hwnd, assets, arguments):
        self.hwnd = hwnd
        self.bounds = None
        self.client_size = None
        self.get_client_rect = _bind(C.WinDLL("user32"), "GetClientRect", W.BOOL, W.HWND, C.POINTER(W.RECT))
        self.events = SimpleQueue()
        self.profile = TemporaryDirectory(prefix="rpkrkr-ruffle-", ignore_cleanup_errors=True)
        self.process = None
        try:
            self.process = Popen([str(executable), str(hwnd), str(assets), self.profile.name], stdin=PIPE,
                                 stdout=PIPE, stderr=DEVNULL, creationflags=CREATE_NO_WINDOW,
                                 text=True, encoding="utf-8", bufsize=1)
            Thread(target=self._read, args=(self.process.stdout,), daemon=True).start()
            try:
                ready = json.loads(self.events.get(timeout=6))
            except (Empty, ValueError) as error:
                raise OSError("WebView2 did not initialize") from error
            if ready != ["ready"]:
                raise OSError(str(ready))
            self._send("open", arguments)
        except BaseException:
            self.close()
            raise

    def _read(self, output):
        with output:
            for line in output:
                self.events.put(line)
        self.events.put('["stop"]')

    def _send(self, operation, *arguments):
        stream = self.process.stdin
        if not stream.closed:
            try:
                stream.write(json.dumps([operation, *arguments]) + "\n")
                stream.flush()
            except (BrokenPipeError, OSError):
                stream.close()

    def play(self, value):
        self._send("play", value)

    def position(self, *bounds):
        self.bounds = bounds
        self._resize(force=True)

    def _resize(self, *, force=False):
        rect = W.RECT()
        if self.get_client_rect(self.hwnd, C.byref(rect)):
            client_size = (rect.right, rect.bottom)
            if self.bounds is not None and (force or client_size != self.client_size):
                self.client_size = client_size
                self._send("bounds", *self.bounds)

    def poll(self):
        self._resize()
        try:
            return self.events.get_nowait()
        except Empty:
            return None

    def close(self):
        process = self.process
        if process is not None:
            self._send("close")
            try:
                process.wait(timeout=1)
            except TimeoutExpired:
                process.kill()
                process.wait()
            process.stdin.close()
            self.process = None
        self.profile.cleanup()


def windows_player(gamedir, storage):
    root = Path(gamedir) / "rpkrkr_ruffle"
    executable = root / "windows-host" / "RuffleHost.exe"
    assets = root / "web"
    hwnd = storage.get_window_hwnd()
    if hwnd and executable.is_file() and (assets / "native.html").is_file():
        return lambda arguments: WindowsHost(executable, hwnd, assets, arguments)
    return None
