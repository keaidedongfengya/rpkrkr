"""The KiriKiri SWF overlay, backed by Ruffle."""

import os
from pathlib import Path, PurePosixPath
import platform
from shutil import which
from tempfile import TemporaryDirectory
from urllib.parse import parse_qsl
from weakref import WeakSet, ref

from . import PythonPlugin
from .tjs import TjsRuntimeError


FLASH_UNAVAILABLE = "Cannot create window instance (Flash player ActiveX is not installed ?)"


def _renpy_config():
    try:
        from renpy import config
    except ImportError:
        return None
    return config


def _desktop_executable(bases, target):
    override = os.environ.get("RPKRKR_RUFFLE")
    if override:
        return which(override)
    if target == "Windows":
        command = "windows/ruffle.exe"
    elif target == "macOS":
        command = "macos/Ruffle.app/Contents/MacOS/ruffle"
    else:
        arch = "aarch64" if platform.machine().lower() in ("aarch64", "arm64") else "x86_64"
        command = f"linux-{arch}/ruffle"
    for base in bases:
        executable = which(str(Path(base) / "rpkrkr_ruffle" / command))
        if executable:
            return executable
    return which("ruffle")


class _DesktopPlayer:
    def __init__(self, executable, data, params):
        self.directory = TemporaryDirectory(prefix="rpkrkr-swf-")
        self.movie = Path(self.directory.name) / "movie.swf"
        self.process = None
        self.command = [executable, "--no-gui"]
        for name, value in parse_qsl(params, keep_blank_values=True):
            self.command.extend(("-P", name + "=" + value))
        self.command.append(str(self.movie))
        try:
            self.movie.write_bytes(data)
        except OSError:
            self.directory.cleanup()
            raise

    def play(self):
        from subprocess import DEVNULL, Popen

        if self.process is None or self.process.poll() is not None:
            self.process = Popen(self.command, stdin=DEVNULL, stdout=DEVNULL, stderr=DEVNULL)

    def stop(self):
        from subprocess import TimeoutExpired

        process, self.process = self.process, None
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=0.25)
            except TimeoutExpired:
                process.kill()
                process.wait()

    def poll(self, owner):
        if self.process is not None and self.process.poll() is not None:
            self.process = None
            return [("stop",)]
        return []

    def close(self):
        self.stop()
        self.directory.cleanup()


class _Overlay:
    def __init__(self, owner, notify, player, context):
        self.owner, self.notify = ref(owner), notify
        self.player, self.context = player, context
        self.status = "unload"
        self.closed = False
        self.cancel_poll = context.schedule(0, self.poll)

    def set_status(self, status):
        if status == self.status:
            return
        self.status = status
        owner = self.owner()
        if owner is not None and not owner.invalid:
            self.notify(owner, "onStatusChanged", [status])

    def play(self):
        try:
            self.player.play()
        except OSError as error:
            raise TjsRuntimeError(FLASH_UNAVAILABLE) from error
        self.set_status("play")

    def stop(self):
        self.player.stop()
        self.set_status("stop")

    def poll(self):
        if self.closed:
            return
        owner = self.owner()
        if owner is None or owner.invalid:
            self.close()
            return
        try:
            for name, *args in self.player.poll(owner):
                if self.closed or owner.invalid:
                    break
                if name == "stop":
                    self.set_status("stop")
                elif name == "error":
                    self.context.log("Ruffle: " + args[0])
                    self.set_status("stop")
                elif name == "command":
                    self.notify(owner, "onCallbackCommand", args)
        finally:
            if not self.closed and not owner.invalid:
                self.cancel_poll = self.context.schedule(33, self.poll)

    def close(self):
        if not self.closed:
            self.closed = True
            self.cancel_poll()
            self.player.close()


def install(context):
    overlays = WeakSet()
    storage = context.storage

    def open_overlay(name, owner, notify):
        source, _, params = name.partition("?")
        target = storage.get_os_name() if storage is not None else ""
        factory = None
        if target == "Web":
            from .ruffle_web import web_player_factory
            factory = web_player_factory(context)
        elif target in ("Android", "iOS"):
            from .ruffle_native import NativePlayer, android_player, ios_player
            host = android_player() if target == "Android" else ios_player(getattr(_renpy_config(), "gamedir", None))
            if host is not None:
                factory = lambda data, filename, params: NativePlayer(context, host, data, filename, params)
        elif storage is not None and storage.supports_desktop_host():
            config = _renpy_config()
            bases = [base for attr in ("gamedir", "renpy_base") if (base := getattr(config, attr, None))]
            executable = _desktop_executable(bases, target)
            host = None
            embedded = None
            for base in bases:
                if target == "Windows" and storage.supports_windows_host():
                    from .ruffle_windows import windows_player
                    host = windows_player(base, storage)
                elif target == "macOS":
                    from .ruffle_macos import macos_player
                    host = macos_player(base)
                elif target == "Linux":
                    from .ruffle_linux import linux_player
                    embedded = linux_player(base, context, owner)
                if host is not None or embedded is not None:
                    break
            if host is not None or embedded is not None or executable:
                def factory(data, filename, params):
                    if embedded is not None:
                        try:
                            return embedded(data, filename, params)
                        except OSError as error:
                            storage.log("Ruffle Chromium: " + str(error))
                    if host is not None:
                        from .ruffle_native import NativePlayer
                        try:
                            return NativePlayer(context, host, data, filename, params)
                        except OSError as error:
                            storage.log("Ruffle WebView2: " + str(error))
                    if executable:
                        return _DesktopPlayer(executable, data, params)
                    raise TjsRuntimeError(FLASH_UNAVAILABLE)
        if factory is None:
            raise TjsRuntimeError(FLASH_UNAVAILABLE)

        try:
            data = storage.storage_read(source)
            basename = PurePosixPath(source.replace("\\", "/").rsplit(">", 1)[-1]).name
            player = factory(data, basename, params)
        except OSError as error:
            raise TjsRuntimeError("Cannot open Flash storage: " + source) from error
        overlay = _Overlay(owner, notify, player, context)
        overlays.add(overlay)
        return overlay

    def uninstall():
        return all(overlay.closed for overlay in overlays)

    def close_overlays():
        for overlay in tuple(overlays):
            overlay.close()

    context.defer(close_overlays)
    context.video_format(".swf", open_overlay)
    return uninstall


PLUGINS = (PythonPlugin("krflash.dll", install),)
