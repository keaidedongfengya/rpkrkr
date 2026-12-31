# -*- coding: utf-8 -*-
"""Implement KiriKiri's core TJS bindings for system, storage, scripts,
serialization, math, diagnostics, and exceptions.
"""

import math
import os
import platform
import random
import re
import struct
import zlib
import sys
import time
from collections import deque
from email.utils import parsedate_tz
from itertools import count

from ..plugin_cache import plugin_cache_activity, plugin_cache_allowed
from ..utils.text import decode_script_text

from .interp import (
    GlobalProperty, Interpreter, NativeArrayClass, NativeClass, NativeFunction, NativeObject, TjsArray,
    Scope, TjsClass, TjsFunction, TjsObject, TjsRuntimeError, NULL, strict_equal,
    _join_utf16_units, _utf16_units, to_bool, to_int, to_num, to_str,
)
from .structure import HEADER as STRUCTURE_HEADER, parse_text_structure, read_structure, write_structure
from .octet_pack import pack
from .constants import KRKRZ_CONSTANTS
from .host_dialog import TextInputDialog
from .legacy_windows import add_debug_windows

__all__ = ["install_core"]


def _fn(name, cb):
    return NativeFunction(name, cb)


def _empty_method(name):
    return _fn(name, lambda this, args: None)


def _arg(args, i, default=None):
    return args[i] if i < len(args) else default


def _file_storage_name(path):
    path = os.path.abspath(path).replace(os.sep, "/")
    if os.name == "nt":
        path = path.translate(str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz"))
        if path.startswith("//"):
            return "file:" + path
        if len(path) > 1 and path[1] == ":":
            path = path[0] + path[2:]
    return "file://./" + path.lstrip("/")


def _krkr_int32(value):
    if value is not None and not isinstance(value, (int, float, str)):
        raise TjsRuntimeError("Cannot convert the value to an Integer")
    return ((to_int(value) + 0x80000000) & 0xffffffff) - 0x80000000


def _krkr_string(value):
    if isinstance(value, bytes):
        raise TjsRuntimeError("Cannot convert an Octet to a String")
    return to_str(value).partition("\0")[0]


def _acquire_app_lock(name):
    # Keep each successful lock alive until the game process exits.
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        acquire = kernel.CreateMutexW
        acquire.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
        acquire.restype = wintypes.HANDLE
        ctypes.set_last_error(0)
        handle = acquire(None, True, name)
        if not handle:
            return 0
        if ctypes.get_last_error() == 0:
            return 1
        close = kernel.CloseHandle
        close.argtypes = (wintypes.HANDLE,)
        close.restype = wintypes.BOOL
        close(handle)
        return 0

    if not name:
        return 1

    from hashlib import sha256
    from tempfile import gettempdir

    try:
        import fcntl
    except ImportError:
        return 0

    directory = os.path.join(gettempdir(), "rpkrkr-locks-%d" % os.getuid())
    filename = sha256(name.encode("utf-16-le", "surrogatepass")).hexdigest()
    try:
        os.makedirs(directory, mode=0o700, exist_ok=True)
        fd = os.open(os.path.join(directory, filename), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    except OSError:
        return 0
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return 0
    return 1


_REGISTRY_HIVES = (
    "HKEY_CLASSES_ROOT", "HKEY_CURRENT_CONFIG", "HKEY_CURRENT_USER",
    "HKEY_LOCAL_MACHINE", "HKEY_USERS", "HKEY_PERFORMANCE_DATA", "HKEY_DYN_DATA",
)


def _read_registry_value(path):
    if os.name != "nt" or not path:
        return None

    import winreg

    hive = winreg.HKEY_CURRENT_USER
    for prefix in _REGISTRY_HIVES:
        if path.startswith(prefix):
            hive = getattr(winreg, prefix, None)
            path = path[len(prefix):]
            break
    if hive is None:
        return None

    key_name, _, value_name = path.removeprefix("\\").rpartition("\\")
    try:
        with winreg.OpenKey(hive, key_name, access=winreg.KEY_READ) as key:
            value, kind = winreg.QueryValueEx(key, value_name)
    except OSError:
        return None
    if kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
        return value.partition("\0")[0]
    if kind == winreg.REG_DWORD:
        return value
    if kind == winreg.REG_DWORD_BIG_ENDIAN and isinstance(value, bytes) and len(value) == 4:
        return int.from_bytes(value, "big")
    return None


# ============================================================================
# System
# ============================================================================


def _make_system(interp, backend):
    from .. import __version__

    def _set_member(name, value):
        if name != "eventDisabled":
            return False
        sys_obj.props[name] = int(to_bool(value))
        return True

    sys_obj = NativeObject(setter=_set_member, static_class_name="System")
    sys_obj.set("System", _empty_method("System"))
    sys_obj.set("finalize", _empty_method("finalize"))

    sys_obj.set("exePath", backend.get_exe_path() + os.sep)
    sys_obj.set("dataPath", backend.get_data_path())
    sys_obj.set("personalPath", backend.get_personal_path())
    sys_obj.set("appDataPath", backend.get_personal_path())
    sys_obj.set("title", backend.get_title())
    sys_obj.set("version", 1000)
    sys_obj.set("versionString", "KiriKiri 2.32 (Ren'Py compat)")
    sys_obj.set("versionInformation", "rpkrkr " + __version__ + "\n" + sys_obj.get("versionString"))
    os_name = backend.get_os_name()
    sys_obj.set("osName", os_name)
    # Android scripts use this branch for mobile window geometry, where the
    # host already fits a logical game canvas into the device's display.
    sys_obj.set("platformName", "Android" if os_name == "Android" else "RenPy")
    sys_obj.set("eventDisabled", False)
    exit_flags = {"exitOnWindowClose": 1, "exitOnNoWindowStartup": 1}

    def _set_exit_flag(name, value):
        if value is not None and not isinstance(value, (int, float, str)):
            raise TjsRuntimeError("Cannot convert the value to an Integer")
        exit_flags[name] = int(bool(to_int(value) & 0xffffffff))

    for name in exit_flags:
        sys_obj.set(name, GlobalProperty(
            _fn("get_" + name, lambda t, a, key=name: exit_flags[key]),
            _fn("set_" + name, lambda t, a, key=name: _set_exit_flag(key, a[0])),
        ))
    for name in ("exceptionHandler", "onActivate", "onDeactivate"):
        sys_obj.set(name, NULL)
    exe_bits = struct.calcsize("P") * 8
    machine = platform.machine().lower()
    sys_obj.set("exeBits", GlobalProperty(_fn("getExeBits", lambda t, a: exe_bits), None))
    sys_obj.set("osBits", GlobalProperty(_fn("getOsBits", lambda t, a:
        64 if "64" in machine or os.environ.get("PROCESSOR_ARCHITEW6432") else exe_bits), None))
    sys_obj.set("processorNum", GlobalProperty(_fn("getProcessorNum", lambda t, a: os.cpu_count() or 1), None))
    sys_obj.set("exeName", GlobalProperty(_fn("getExeName", lambda t, a: _file_storage_name(sys.executable)), None))
    sys_obj.set("savedGamesPath", GlobalProperty(_fn("getSavedGamesPath", lambda t, a: backend.get_saved_games_path()), None))
    sys_obj.set("touchDevice", GlobalProperty(_fn("getTouchDevice", lambda t, a: backend.get_touch_devices()), None))

    _start = time.monotonic()

    def _get_tick_count(this, args):
        return int((time.monotonic() - _start) * 1000)

    sys_obj.set("getTickCount", _fn("getTickCount", _get_tick_count))

    continuous_handlers = []
    continuous_pending = False
    continuous_serial = count()

    def _continuous_image_prediction():
        gui = getattr(interp.schedule_gui_event, "__self__", None)
        return getattr(gui, "callback_image_prediction", None)

    def _schedule_continuous():
        nonlocal continuous_pending
        if continuous_handlers and not continuous_pending and interp.schedule_gui_event is not None:
            with plugin_cache_activity(True, independent=True):
                interp.schedule_gui_event(16, _deliver_continuous)
            continuous_pending = True

    def _deliver_continuous():
        nonlocal continuous_pending
        continuous_pending = False
        tick = _get_tick_count(None, [])
        try:
            for registration in tuple(continuous_handlers):
                if to_bool(sys_obj.get("eventDisabled")):
                    break
                callback, token, cache_allowed = registration
                registered = registration in continuous_handlers
                if not registered and not any(current is callback or current == callback
                                              for current, _, _ in continuous_handlers):
                    continue
                if not hasattr(callback, "call"):
                    _remove_continuous_handler(None, [callback])
                    continue
                try:
                    with plugin_cache_activity(cache_allowed, independent=True):
                        prediction = _continuous_image_prediction() if registered else None
                        if prediction is not None:
                            prediction.run(token, callback.call, interp, None, [tick])
                        else:
                            callback.call(interp, None, [tick])
                except Exception:
                    _remove_continuous_handler(None, [callback])
                    raise
        finally:
            _schedule_continuous()

    def _continuous_handler(args):
        callback = _arg(args, 0)
        if callback is not NULL and not isinstance(callback, (TjsObject, TjsClass)) and not hasattr(callback, "call"):
            raise TjsRuntimeError("A continuous handler must be an object")
        return callback

    def _add_continuous_handler(this, args):
        callback = _continuous_handler(args)
        if callback is NULL:
            return
        if not any(strict_equal(callback, current) for current, _, _ in continuous_handlers):
            token = ("continuous", next(continuous_serial))
            continuous_handlers.append((callback, token, plugin_cache_allowed()))
        _schedule_continuous()

    def _remove_continuous_handler(this, args):
        callback = _continuous_handler(args)
        prediction = _continuous_image_prediction()
        remaining = []
        for current, token, cache_allowed in continuous_handlers:
            if strict_equal(callback, current):
                if prediction is not None:
                    prediction.invalidate(token)
            else:
                remaining.append((current, token, cache_allowed))
        continuous_handlers[:] = remaining

    sys_obj.set("addContinuousHandler", _fn("addContinuousHandler", _add_continuous_handler))
    sys_obj.set("removeContinuousHandler", _fn("removeContinuousHandler", _remove_continuous_handler))

    def _get_key_state(this, args):
        if not args:
            raise TjsRuntimeError("System.getKeyState requires a virtual key code")
        read_state = getattr(backend, "get_key_state", None)
        current = _arg(args, 1, True)
        if any(value is not None and not isinstance(value, (int, float, str))
               for value in (args[0], current)):
            raise TjsRuntimeError("System.getKeyState requires numeric arguments")
        code = to_int(args[0]) & 0xFFFFFFFF
        current = (to_int(current) & 0xFFFFFFFF) != 0
        return read_state(code, current) if read_state else 0

    sys_obj.set("getKeyState", _fn("getKeyState", _get_key_state))

    def _inform(this, a):
        backend.log("System.inform: " + to_str(_arg(a, 0, "")))
        return None

    sys_obj.set("inform", _fn("inform", _inform))

    def _input_string(this, args):
        if len(args) < 3:
            raise TjsRuntimeError("System.inputString requires a caption, prompt and initial string")
        return backend.input_string(TextInputDialog(*map(_krkr_string, args[:3])))

    sys_obj.set("inputString", _fn("inputString", _input_string))

    def _exit(this, a):
        code = to_int(_arg(a, 0))
        quit_game = getattr(backend, "quit", None)
        if quit_game is not None:
            return quit_game(code)
        raise SystemExit(code)

    def _terminate(this, args):
        code = to_int(_arg(args, 0))
        if interp.schedule_gui_event is None:
            _exit(this, [code])
        else:
            interp.schedule_gui_event(0, lambda: _exit(this, [code]))

    sys_obj.set("exit", _fn("exit", _exit))
    sys_obj.set("terminate", _fn("terminate", _terminate))

    def _register_name_reader(name, reader):
        def check_args(this, args):
            if not args:
                raise TjsRuntimeError("System.%s requires a name" % name)

        def invoke(this, args):
            check_args(this, args)
            if isinstance(args[0], bytes):
                raise TjsRuntimeError("Cannot convert an octet to a name")
            return reader(to_str(args[0]).partition("\0")[0])

        sys_obj.set(name, NativeFunction(name, invoke, without_result=check_args))

    _register_name_reader("createAppLock", lambda name: _acquire_app_lock(name) if backend.supports_desktop_host() else 1)
    _register_name_reader("readRegValue", lambda name: _read_registry_value(name) if backend.supports_windows_host() else None)
    sys_obj.set("releaseAppLock", _fn("releaseAppLock", lambda t, a: None))
    arguments = {}
    for argument in getattr(backend, "program_arguments", sys.argv[1:]):
        if argument.startswith("-"):
            name, separator, value = argument.partition("=")
            arguments.setdefault(name, value if separator else "yes")
    interp.trace_enabled = arguments.get("-debug") == "yes"
    draw_threads = _krkr_int32(arguments.get("-drawthread", 1))

    def _set_draw_threads(this, args):
        nonlocal draw_threads
        draw_threads = _krkr_int32(args[0])

    sys_obj.set("drawThreadNum", GlobalProperty(
        _fn("get_drawThreadNum", lambda t, a: draw_threads),
        _fn("set_drawThreadNum", _set_draw_threads),
    ))

    def _get_argument(this, args):
        if not args:
            raise TjsRuntimeError("System.getArgument requires a name")
        return arguments.get(to_str(args[0]))

    def _set_argument(this, args):
        if len(args) < 2:
            raise TjsRuntimeError("System.setArgument requires a name and value")
        arguments[to_str(args[0])] = to_str(args[1])

    sys_obj.set("getArgument", _fn("getArgument", _get_argument))
    sys_obj.set("setArgument", _fn("setArgument", _set_argument))

    def _create_uuid(this, a):
        import uuid
        return str(uuid.uuid4())

    sys_obj.set("createUUID", _fn("createUUID", _create_uuid))

    width, height = backend.get_screen_size() if hasattr(backend, "get_screen_size") else (640, 480)
    sys_obj.set("screenWidth", width)
    sys_obj.set("screenHeight", height)
    sys_obj.set("desktopLeft", 0)
    sys_obj.set("desktopTop", 0)
    sys_obj.set("desktopWidth", width)
    sys_obj.set("desktopHeight", height)

    # System settings.
    sys_obj.set("volume", 100)
    sys_obj.set("fullScreen", False)
    sys_obj.set("mouseCursor", 0)

    def _set_volume(this, a):
        this.set("volume", to_int(_arg(a, 0, 100)))
        try:
            from renpy import exports as renpy
            renpy.sound.set_volume(to_int(_arg(a, 0, 100)) / 100.0)
        except Exception:
            pass
        return None

    def _set_fullscreen(this, a):
        value = to_bool(_arg(a, 0, False))
        this.set("fullScreen", value)
        if hasattr(backend, "set_fullscreen"):
            backend.set_fullscreen(value)
        return None

    def _set_mouse_cursor(this, a):
        this.set("mouseCursor", to_int(_arg(a, 0, 0)))
        return None

    def _add_auto_path(this, a):
        return None

    def _launch_target(this, args):
        if not args:
            raise TjsRuntimeError("System.shellExecute requires a target")
        target = _krkr_string(args[0])
        parameters = _krkr_string(_arg(args, 1))
        if not target or not backend.supports_desktop_host():
            return 0
        try:
            from urllib.parse import urlsplit

            cwd = backend.get_host_working_directory()
            local = backend.storage_local_path(target)
            is_local = local is not None and os.path.exists(local)
            if backend.supports_windows_host():
                os.startfile(local if is_local else target, arguments=parameters, cwd=cwd, show_cmd=1)
                return 1

            from shlex import split
            from subprocess import DEVNULL, Popen
            from shutil import which

            # A relative PATH entry has the same meaning as it does for a child started in cwd.
            path = os.pathsep.join(os.path.join(cwd, entry) for entry in os.get_exec_path())
            executable = None
            if is_local and os.path.isfile(local) and os.access(local, os.X_OK):
                executable = local
            elif not is_local and os.path.basename(target) == target:
                executable = which(target, path=path)
            if executable:
                command = [executable, *split(parameters)]
            else:
                scheme = urlsplit(target).scheme
                if not is_local and (not scheme or scheme == "file" or len(scheme) == 1):
                    return 0
                opener = "open" if backend.get_os_name() == "macOS" else "xdg-open"
                command = [opener, local if is_local else target]
            process = Popen(command, cwd=cwd, stdin=DEVNULL, stdout=DEVNULL, stderr=DEVNULL)
            from threading import Thread

            Thread(target=process.wait, daemon=True).start()
            return 1
        except (OSError, ValueError):
            return 0

    def _run_command(this, args):
        if not args:
            raise TjsRuntimeError("System.system requires a command")
        command = _krkr_string(args[0])
        if not backend.supports_desktop_host():
            return -1
        from subprocess import run

        try:
            result = run(command, shell=True, cwd=backend.get_host_working_directory()).returncode
        except OSError:
            result = -1
        compact = this.get("doCompact")
        if compact is not None:
            compact.call(interp, this, [])
        return result

    def _assign_message(this, args):
        from .message_ids import MESSAGE_IDS

        if len(args) < 2:
            raise TjsRuntimeError("System.assignMessage requires a message ID and text")
        name, message = map(_krkr_string, args[:2])
        if name not in MESSAGE_IDS:
            return 0
        interp.messages[name] = message
        return 1

    def _dump_heap(this, args):
        import gc
        from collections import Counter

        counts = Counter(type(obj).__qualname__ for obj in gc.get_objects())
        backend.log("Python heap (GC-tracked objects): %d\n%s" % (
            counts.total(), "\n".join("%s: %d" % pair for pair in counts.most_common()),
        ))

    def _nullpo(this, args):
        os.abort()

    def _show_version(this, a):
        show = getattr(backend, "show_version", None)
        if show is not None:
            show(this.get("versionInformation"))

    sys_obj.set("setVolume", _fn("setVolume", _set_volume))
    sys_obj.set("setFullScreen", _fn("setFullScreen", _set_fullscreen))
    sys_obj.set("setMouseCursor", _fn("setMouseCursor", _set_mouse_cursor))
    sys_obj.set("addAutoPath", _fn("addAutoPath", _add_auto_path))
    sys_obj.set("shellExecute", _fn("shellExecute", _launch_target))
    sys_obj.set("system", _fn("system", _run_command))
    sys_obj.set("assignMessage", _fn("assignMessage", _assign_message))
    sys_obj.set("dumpHeap", _fn("dumpHeap", _dump_heap))
    sys_obj.set("nullpo", _fn("nullpo", _nullpo))
    sys_obj.set("showVersion", _fn("showVersion", _show_version))

    return sys_obj


# ============================================================================
# Storages
# ============================================================================


def _search_optical_volume(label):
    if os.name != "nt":
        return ""

    import ctypes
    from ctypes import wintypes

    kernel = ctypes.windll.kernel32
    drive_type = kernel.GetDriveTypeW
    drive_type.argtypes = (wintypes.LPCWSTR,)
    drive_type.restype = wintypes.UINT
    volume_info = kernel.GetVolumeInformationW
    volume_info.argtypes = (wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD, wintypes.LPDWORD,
                            wintypes.LPDWORD, wintypes.LPDWORD, wintypes.LPWSTR, wintypes.DWORD)
    volume_info.restype = wintypes.BOOL
    lowercase_ascii = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
    label = label.translate(lowercase_ascii)
    volume_name = ctypes.create_unicode_buffer(256)
    for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        root = letter + ":\\"
        if drive_type(root) != 5:  # DRIVE_CDROM
            continue
        found = volume_info(root, volume_name, len(volume_name), None, None, None, None, 0)
        if found and volume_name.value.translate(lowercase_ascii) == label:
            return letter
    return ""


def _make_storages(interp, backend):
    from .native import archive_storage_parts, local_file_storage

    st = NativeObject(static_class_name="Storages")
    st.set("finalize", _empty_method("finalize"))
    # XP3 files are expanded on import, so there are no runtime XP3 handles to evict.
    st.set("clearArchiveCache", _empty_method("clearArchiveCache"))
    if not hasattr(backend, "auto_paths"):
        backend.auto_paths = []

    def _is_existent(this, a):
        name = to_str(_arg(a, 0, ""))
        # An empty storage name is accepted so optional audio tags can be restored by KAG.
        if not name:
            return True
        return backend.find_storage(name) is not None

    st.set("isExistentStorage", _fn("isExistentStorage", _is_existent))

    def _add_auto_path(this, a):
        backend.add_auto_path(to_str(_arg(a, 0, "")))

    st.set("addAutoPath", _fn("addAutoPath", _add_auto_path))

    def _remove_auto_path(this, a):
        backend.remove_auto_path(to_str(_arg(a, 0, "")))

    st.set("removeAutoPath", _fn("removeAutoPath", _remove_auto_path))

    def _resolve(name):
        return backend.find_storage(name) or name

    def _get_file(this, a):
        name = _resolve(to_str(_arg(a, 0, "")))
        try:
            return backend.storage_read(name)
        except Exception:
            return None

    st.set("getFile", _fn("getFile", _get_file))

    def _open(this, a):
        name = _resolve(to_str(_arg(a, 0, "")))
        try:
            data = backend.storage_read(name)
        except Exception:
            return None
        return data

    st.set("open", _fn("open", _open))

    def _storage_part(this, args, part):
        if not args:
            raise TjsRuntimeError("Storages.%s requires a storage name" % part)
        name = to_str(args[0])
        archive = archive_storage_parts(name)
        start = max(name.rfind("\\"), name.rfind("/"), name.rfind(">"),
                    len(archive[0]) if archive else -1) + 1
        if part == "extractStoragePath":
            return name[:start]
        if part == "extractStorageName":
            return name[start:]
        dot = name.rfind(".", start)
        if part == "extractStorageExt":
            return name[dot:] if dot >= 0 else ""
        return name[:dot] if dot >= 0 else name

    for part in ("extractStoragePath", "extractStorageName", "extractStorageExt", "chopStorageExt"):
        st.set(part, _fn(part, lambda t, a, name=part: _storage_part(t, a, name)))

    def _get_local_name(this, args):
        name = to_str(_arg(args, 0, ""))
        if backend.plugin_storage_scheme(name):
            raise TjsRuntimeError("Cannot get a local filename for " + name)
        archive = archive_storage_parts(name)
        if archive is not None:
            return archive[1].replace("\\", "/").rsplit("/", 1)[-1]
        return local_file_storage(name) or name.rsplit("/", 1)[-1]

    st.set("getLocalName", _fn("getLocalName", _get_local_name))

    def _get_full_path(this, a):
        name = to_str(_arg(a, 0, ""))
        return backend.placed_storage(name) or name

    st.set("getFullPath", _fn("getFullPath", _get_full_path))
    st.set("getPlacedPath", _fn("getPlacedPath", lambda t, a:
                               backend.placed_storage(to_str(_arg(a, 0, ""))) or ""))

    def _check_search_cd(this, args):
        if not args:
            raise TjsRuntimeError("Storages.searchCD requires a volume label")

    def _search_cd(this, args):
        _check_search_cd(this, args)
        if isinstance(args[0], bytes):
            raise TjsRuntimeError("Cannot convert an octet to a volume label")
        if not backend.supports_windows_host():
            return ""
        return _search_optical_volume(to_str(args[0]).partition("\0")[0])

    st.set("searchCD", NativeFunction("searchCD", _search_cd, without_result=_check_search_cd))

    def _select_file(this, args):
        from .host_dialog import FileDialog
        from .native import local_file_storage

        params = _arg(args, 0)
        if not isinstance(params, TjsObject) or params is NULL:
            raise TjsRuntimeError("Storages.selectFile requires an options object")

        def get(key):
            return interp.get_member(params, key)

        def local_path(key):
            path = _krkr_string(get(key))
            if not path:
                return ""
            return local_file_storage(path) or os.path.normpath(os.path.join(backend.get_exe_path(), path))

        filters = get("filter")
        if isinstance(filters, TjsObject):
            values = (interp.get_member(filters, i) for i in range(to_int(interp.get_member(filters, "count"))))
        else:
            values = () if filters is None else (filters,)
        entries = []
        for value in values:
            label, sep, pattern = _krkr_string(value).partition("|")
            entries.append((label, pattern if sep else label))
        options = FileDialog(local_path("name"), local_path("initialDir"), _krkr_string(get("title")),
                             _krkr_string(get("defaultExt")), tuple(entries), _krkr_int32(get("filterIndex")),
                             to_bool(get("save")))
        chosen = backend.select_file(options)
        if chosen is None:
            return 0
        path, index = chosen
        interp.set_member(params, "filterIndex", index)
        interp.set_member(params, "name", _file_storage_name(path))
        return 1

    st.set("selectFile", _fn("selectFile", _select_file))
    return st


# ============================================================================
# Scripts
# ============================================================================


def _make_scripts(interp, backend):
    sc = NativeObject(static_class_name="Scripts")
    sc.set("Scripts", _empty_method("Scripts"))
    sc.set("finalize", _empty_method("finalize"))
    sc.set("textEncoding", getattr(backend, "text_encoding", "auto"))

    def _run_storage(a, *, expression, result_required=True):
        if not a:
            raise TjsRuntimeError("Scripts requires a storage name")
        name = to_str(a[0])
        if backend.host_storage_unavailable(name):
            return None
        context = _arg(a, 2)
        try:
            path = backend.find_storage(name) or name
            raw = _read_storage(backend, path, _arg(a, 1), placed=True)
        except (FileNotFoundError, KeyError) as error:
            raise TjsRuntimeError("Cannot find script storage %s" % name) from error
        shortname = path.replace("\\", "/").rsplit(">", 1)[-1].rsplit("/", 1)[-1]
        if expression:
            from .bytecode import execute_bytecode, is_bytecode

            if is_bytecode(raw):
                return execute_bytecode(raw, interp, shortname, None if context is NULL else context)
            text = _decode_tjs(raw, to_str(sc.get("textEncoding")))
            return interp.eval_source(text, shortname, context=context, result_required=result_required)
        return interp.run_source(raw, shortname, encoding=to_str(sc.get("textEncoding")), context=context)

    def _eval(this, a, *, result_required=True):
        if not a:
            raise TjsRuntimeError("Scripts.eval requires an expression")
        return interp.eval_source(to_str(a[0]), to_str(_arg(a, 1)) or "<eval>",
                                  line_offset=to_int(_arg(a, 2)), context=_arg(a, 3),
                                  result_required=result_required)

    def _exec(this, a):
        if not a:
            raise TjsRuntimeError("Scripts.exec requires a script")
        return interp.run_source(to_str(a[0]), to_str(_arg(a, 1)) or "<exec>",
                                 line_offset=to_int(_arg(a, 2)), context=_arg(a, 3))

    sc.set("execStorage", _fn("execStorage", lambda this, a: _run_storage(a, expression=False)))
    sc.set("evalStorage", NativeFunction("evalStorage", lambda this, a: _run_storage(a, expression=True),
                                       without_result=lambda this, a: _run_storage(
                                           a, expression=True, result_required=False)))
    sc.set("eval", NativeFunction("eval", _eval, without_result=lambda this, a: _eval(
        this, a, result_required=False)))
    sc.set("exec", _fn("exec", _exec))

    def _compile_storage(this, args):
        from .bytecode_export import export_bytecode

        if len(args) < 2:
            raise TjsRuntimeError("Scripts.compileStorage requires source and output storage names")
        source, output = map(_krkr_string, args[:2])
        if backend.host_storage_unavailable(source) or backend.host_storage_unavailable(output):
            return None
        needs_result, debug, expression = (bool(_krkr_int32(_arg(args, i))) for i in (2, 3, 4))
        try:
            raw = _read_storage(backend, source)
        except (FileNotFoundError, KeyError) as error:
            raise TjsRuntimeError("Cannot find script storage %s" % source) from error
        text = _decode_tjs(raw, _krkr_string(sc.get("textEncoding"))).partition("\0")[0]
        binary = export_bytecode(text, source, expression=expression, needs_result=needs_result,
                                 debug=debug, preprocessor=interp.preprocessor)
        backend.storage_write(output, binary)

    sc.set("compileStorage", _fn("compileStorage", _compile_storage))

    def _class_names(this, args):
        target = _arg(args, 0)
        if target is None or target is NULL:
            raise TjsRuntimeError("Scripts.getClassNames requires an object")
        if not isinstance(target, (TjsObject, TjsClass)) and not hasattr(target, "call"):
            raise TjsRuntimeError("Scripts.getClassNames requires an object")

        if isinstance(target, (TjsObject, TjsClass)):
            return TjsArray(interp.class_instance_names(target))
        return TjsArray()

    sc.set("getClassNames", _fn("getClassNames", _class_names))

    def _set_call_missing(this, args):
        if not args or (not isinstance(args[0], (TjsObject, TjsClass)) and not hasattr(args[0], "call")):
            raise TjsRuntimeError("Scripts.setCallMissing requires an object")
        obj = args[0]
        if obj is not NULL and isinstance(obj, (TjsObject, TjsClass)) and obj._call_missing is not None:
            obj._call_missing = True

    sc.set("setCallMissing", _fn("setCallMissing", _set_call_missing))

    def _trace(this, a):
        value = _arg(a, 0)
        if value is not None and not isinstance(value, (int, float, str)):
            raise TjsRuntimeError("Scripts.getTraceString requires a numeric limit")
        limit = ((to_int(value) + 0x80000000) & 0xffffffff) - 0x80000000
        return interp.get_trace_string(limit)

    sc.set("getTraceString", _fn("getTraceString", _trace))

    def _dump(this, a):
        trace = interp.get_trace_string()
        lines = ["TJS Context Dump", ""]
        if trace:
            lines.extend((trace, ""))
        lines.append("Global members:")
        lines.extend("%s (%s)" % (name, interp.type_name(value))
                     for name, value in sorted(interp.globals.props.items()))
        path = os.path.join(backend.get_data_path(), os.path.basename(sys.executable) + ".dump.txt")
        try:
            backend.write_debug_log(path, "\r\n".join(lines) + "\r\n", clear=True)
        except (OSError, KeyError, ValueError):
            return
        backend.log("Dumped to " + path)

    sc.set("dump", _fn("dump", _dump))

    def _dump_strings(this, args):
        import gc

        root = interp.global_scope
        pending = [root]
        for value in gc.get_objects():
            if isinstance(value, Scope):
                scope = value
                while scope.parent is not None:
                    scope = scope.parent
                if scope is root:
                    pending.append(value)
        seen = set()
        strings = []
        while pending:
            value = pending.pop()
            if id(value) in seen:
                continue
            seen.add(id(value))
            if isinstance(value, str):
                strings.append(value.partition("\0")[0])
            elif isinstance(value, Scope):
                pending.extend(value.vars.values())
                pending.append(value.this_obj)
            elif isinstance(value, TjsObject):
                pending.extend(value.props.values())
                if isinstance(value, TjsArray):
                    pending.extend(value.items)
            elif isinstance(value, TjsClass):
                pending.extend(value.members.values())

        encoding = "mbcs" if backend.supports_windows_host() else "utf-8"
        try:
            data = (os.linesep.join(strings) + os.linesep).encode(encoding, "replace")
            backend.write_diagnostic_dump("string.txt", data)
        except OSError:
            pass

    sc.set("dumpStringHeap", _fn("dumpStringHeap", _dump_strings))

    return sc


def _decode_tjs(raw, encoding="auto"):
    if isinstance(raw, str):
        return raw
    return decode_script_text(raw, encoding)


def _storage_offset(mode):
    offset = re.search(r"o([0-9]*)", to_str(mode))
    return int(offset[1] or 0) if offset else None


def _read_storage(backend, name, mode=None, *, placed=False):
    path = name if placed else backend.find_storage(name) or name
    offset = _storage_offset(mode)
    if offset is None:
        return backend.storage_read(path)
    with backend.storage_open(path) as stream:
        stream.seek(offset)
        return stream.read()


def _write_storage(backend, name, raw, mode=None):
    offset = _storage_offset(mode)
    if offset is None:
        backend.storage_write(name, raw)
    else:
        with backend.storage_update(name, offset) as stream:
            stream.write(raw)


def _encode_storage_text(text, mode):
    raw = text.encode("utf-16-le", "surrogatepass")
    cipher = re.search(r"c([0-9]?)", mode)
    if cipher:
        if cipher[1] not in ("", "1"):
            raise TjsRuntimeError("Unsupported text stream cipher mode")
        scrambled = bytearray(raw)
        for offset in range(0, len(raw), 2):
            unit, = struct.unpack_from("<H", raw, offset)
            unit = ((unit & 0xaaaa) >> 1) | ((unit & 0x5555) << 1)
            struct.pack_into("<H", scrambled, offset, unit)
        return b"\xfe\xfe\x01\xff\xfe" + scrambled
    compression = re.search(r"z([0-9]?)", mode)
    if compression:
        packed = zlib.compress(raw, int(compression[1] or -1))
        return b"\xfe\xfe\x02\xff\xfe" + struct.pack("<QQ", len(packed), len(raw)) + packed
    return b"\xff\xfe" + raw


def _read_binary_structure(backend, name, mode):
    raw = _read_storage(backend, name, mode)
    if isinstance(raw, bytes) and raw.startswith(STRUCTURE_HEADER):
        return read_structure(raw)
    raise TjsRuntimeError("Expected a binary TJS Array: %s" % name)


# ============================================================================
# Dictionary
# ============================================================================


def _tjs_key(k):
    if isinstance(k, str) and k and (k[0].isalpha() or k[0] == "_") and all(
            c.isalnum() or c == "_" for c in k):
        return k
    return _to_tjs_literal(k)


def _to_tjs_literal(v, *, structured=False):
    """Serialize a value as a TJS literal for saveStruct."""
    if v is NULL:
        return "null"
    if v is None:
        return "void"
    if v is True:
        return "true"
    if v is False:
        return "false"
    if isinstance(v, (int, float)):
        if isinstance(v, float) and not math.isfinite(v):
            return "NaN" if math.isnan(v) else ("Infinity" if v > 0 else "-Infinity")
        return repr(v)
    if isinstance(v, bytes):
        return "<% " + v.hex(" ") + " %>"
    if isinstance(v, str):
        s = (v.replace("\\", "\\\\")
              .replace('"', '\\"')
              .replace("\n", "\\n")
              .replace("\r", "\\r")
              .replace("\t", "\\t")
              .replace("\0", "\\x00"))
        s = re.sub(r"[\ud800-\udfff]", lambda match: "\\u%04x" % ord(match[0]), s)
        return '"' + s + '"'
    if isinstance(v, list):
        prefix = "(const) [" if structured else "["
        return prefix + ", ".join(_to_tjs_literal(x, structured=structured) for x in v) + "]"
    if isinstance(v, dict):
        if structured:
            return "(const) %[" + ", ".join(
                "%s => %s" % (_to_tjs_literal(to_str(k)), _to_tjs_literal(val, structured=True))
                for k, val in v.items()) + "]"
        return "%[" + ", ".join(
            "%s : %s" % (_tjs_key(k), _to_tjs_literal(val)) for k, val in v.items()) + "]"
    return "void"


def _make_dictionary(backend):
    d = NativeObject()

    def _check_receiver(this, args):
        if type(this) is not TjsObject or this.cls is not None or this.invalid:
            raise TjsRuntimeError("Dictionary method requires a valid dictionary")

    # The original load/save stubs only validate the receiver.
    d.set("load", _fn("load", _check_receiver))
    d.set("save", _fn("save", _check_receiver))

    def _save_struct(this, a):
        _check_receiver(this, a)
        if not a:
            raise TjsRuntimeError("Dictionary.saveStruct requires a storage name")
        fn = to_str(a[0])
        if backend.host_storage_unavailable(fn):
            return this
        mode = to_str(_arg(a, 1))
        raw = (write_structure(this) if "b" in mode else
               _encode_storage_text(_to_tjs_literal(_to_plain(this), structured=True), mode))
        _write_storage(backend, fn, raw, mode)
        return this

    d.set("saveStruct", _fn("saveStruct", _save_struct))

    def _load_struct(this, a):
        if not a:
            raise TjsRuntimeError("Dictionary.loadStruct requires a storage name")
        receiver = this if type(this) is TjsObject and this.cls is None else None
        if receiver is not None:
            _check_receiver(receiver, a)
        fn = to_str(a[0])
        if backend.host_storage_unavailable(fn):
            return receiver
        if receiver is not None:
            receiver.props.clear()
        raw = _read_storage(backend, fn, _arg(a, 1))
        if not isinstance(raw, bytes) or not raw.startswith(STRUCTURE_HEADER):
            source = _decode_tjs(raw, getattr(backend, "text_encoding", "auto"))
            return parse_text_structure(source, fn)[0]
        data = read_structure(raw)
        if receiver is not None and type(data) is TjsObject:
            receiver.props.update(data.props)
            return receiver
        return data

    d.set("loadStruct", _fn("loadStruct", _load_struct))

    def _assign_struct(this, a):
        src = _arg(a, 0)
        if isinstance(src, TjsObject) and isinstance(this, TjsObject):
            copied = _copy_structure(src, set())
            if isinstance(copied, TjsObject):
                props = dict(copied.props)
                this.props.clear()
                this.props.update(props)
        return None

    d.set("assignStruct", _fn("assignStruct", _assign_struct))

    def _assign_dict(this, a):
        _check_receiver(this, a)
        src = _arg(a, 0)
        if not isinstance(src, TjsObject) or src is NULL or src.invalid:
            raise TjsRuntimeError("Dictionary.assign requires a valid object")
        clear = _arg(a, 1)
        if clear is None or to_int(clear) != 0:
            this.props.clear()
        if isinstance(src, TjsArray):
            for index in range(0, len(src.items) - 1, 2):
                this.set(to_str(src.items[index]), src.items[index + 1])
        else:
            for k in src.visible_keys():
                this.set(k, src.get(k))
        return None

    d.set("assign", _fn("assign", _assign_dict))

    def _clear(this, a):
        if isinstance(this, TjsObject):
            this.props.clear()
        return None

    d.set("clear", _fn("clear", _clear))

    return d



def _copy_structure(value, stack):
    """Copy TJS arrays and dictionaries for assignStruct."""
    if value is NULL:
        return value
    if isinstance(value, TjsArray):
        if id(value) in stack:
            return None
        stack.add(id(value))
        try:
            return TjsArray([_copy_structure(item, stack) for item in value.items])
        finally:
            stack.remove(id(value))
    if type(value) is TjsObject and value.cls is None:
        if id(value) in stack:
            return None
        stack.add(id(value))
        try:
            copied = TjsObject()
            for key in value.visible_keys():
                copied.set(key, _copy_structure(value.props[key], stack))
            return copied
        finally:
            stack.remove(id(value))
    return value


def _to_plain(value, stack=None):
    if value is NULL:
        return value
    if isinstance(value, TjsObject):
        if stack is None:
            stack = set()
        if id(value) in stack:
            return None
        stack.add(id(value))
        try:
            if isinstance(value, TjsArray):
                return [_to_plain(item, stack) for item in value.items]
            return {key: _to_plain(value.get(key), stack) for key in value.visible_keys()}
        finally:
            stack.remove(id(value))
    if isinstance(value, (str, int, float, bool, bytes)) or value is None:
        return value
    return to_str(value)


# ============================================================================
# Math
# ============================================================================


def _make_math(interp, backend):
    m = NativeClass("Math")
    m.methods["Math"] = _empty_method("Math")
    m.methods["finalize"] = _empty_method("finalize")

    for name, value in {"PI": math.pi, "E": math.e, "LN2": math.log(2),
                        "LN10": math.log(10), "LOG2E": math.log2(math.e),
                        "LOG10E": math.log10(math.e), "SQRT1_2": math.sqrt(0.5),
                        "SQRT2": math.sqrt(2)}.items():
        m.static_properties[name] = GlobalProperty(_fn(name, lambda t, a, value=value: value), None)

    def _integral_result(value, operation):
        if not math.isfinite(value) or value == 0:
            return value
        result = float(operation(value))
        return math.copysign(result, value) if not result else result

    def _wrap(name, fn, count):
        def invoke(this, args):
            if len(args) < count:
                raise TjsRuntimeError("Math.%s requires %d arguments" % (name, count))
            values = tuple(float(to_num(value)) for value in args[:count])
            try:
                return fn(*values)
            except ValueError:
                if name == "log" and values[0] == 0:
                    return -math.inf
                if name == "pow" and values[0] == 0 and values[1] < 0:
                    sign = -1 if math.copysign(1, values[0]) < 0 and values[1] % 2 == 1 else 1
                    return math.copysign(math.inf, sign)
                return math.nan
            except OverflowError:
                sign = -1 if name == "pow" and values[0] < 0 and values[1] % 2 == 1 else 1
                return math.copysign(math.inf, sign)
        return _fn(name, invoke)

    def _extreme(args, maximum):
        result = -math.inf if maximum else math.inf
        for arg in args:
            value = float(to_num(arg))
            if math.isnan(value):
                return value
            if not value and not result:
                if (math.copysign(1, value) > 0) == maximum:
                    result = value
            elif (value > result if maximum else value < result):
                result = value
        return result

    unary = {
        "abs": abs,
        "ceil": lambda x: _integral_result(x, math.ceil),
        "floor": lambda x: _integral_result(x, math.floor),
        "sqrt": math.sqrt, "exp": math.exp, "log": math.log,
        "sin": math.sin, "cos": math.cos, "tan": math.tan,
        "asin": math.asin, "acos": math.acos, "atan": math.atan,
        "round": lambda x: _integral_result(x + 0.5, math.floor),
    }
    for name, fn in unary.items():
        m.static_methods[name] = _wrap(name, fn, 1)

    m.static_methods.update({
        "atan2": _wrap("atan2", math.atan2, 2),
        "pow": _wrap("pow", math.pow, 2),
        "max": _fn("max", lambda t, a: _extreme(a, True)),
        "min": _fn("min", lambda t, a: _extreme(a, False)),
        "random": _fn("random", lambda t, a: random.random()),
    })
    m.members["RandomGenerator"] = _make_random_generator(interp)
    m.bound_members = frozenset(("RandomGenerator",))

    return m


def _make_random_generator(interp):
    cls = NativeClass("RandomGenerator")
    count = 624
    mask32 = (1 << 32) - 1

    def _seed_state(seed):
        # TJS uses init_by_array with two 32-bit words, including a zero high word.
        words = [19650218]
        for index in range(1, count):
            prev = words[-1]
            words.append((1812433253 * (prev ^ (prev >> 30)) + index) & mask32)
        keys = seed & mask32, (seed >> 32) & mask32
        index = 1
        for offset in range(count):
            key = offset % 2
            prev = words[index - 1]
            words[index] = ((words[index] ^ ((prev ^ (prev >> 30)) * 1664525))
                            + keys[key] + key) & mask32
            index += 1
            if index == count:
                words[0] = words[-1]
                index = 1
        for _ in range(count - 1):
            prev = words[index - 1]
            words[index] = ((words[index] ^ ((prev ^ (prev >> 30)) * 1566083941))
                            - index) & mask32
            index += 1
            if index == count:
                words[0] = words[-1]
                index = 1
        words[0] = 0x80000000
        return (*words, count)

    def _randomize(this, args):
        if not isinstance(this, (TjsObject, TjsClass)) or cls.name not in interp.class_instance_names(this):
            raise TjsRuntimeError(interp.messages.get("TJSNativeClassCrash", "无效的 object context"))
        generator = random.Random()
        fresh = True
        if args:
            seed = args[0]
            if isinstance(seed, TjsObject):
                state = to_str(interp.get_member(seed, "state"))
                index = interp.get_member(seed, "next")
                left = interp.get_member(seed, "left")
                if (not re.fullmatch("[0-9a-fA-F]{4992}", state)
                        or index is None or left is None):
                    raise TjsRuntimeError("Invalid RandomGenerator state")
                index, left = to_int(index), to_int(left)
                fresh = index == 0 and left == 1
                if not fresh and (not 1 <= index <= count or left != count + 1 - index):
                    raise TjsRuntimeError("Invalid RandomGenerator position")
                if fresh:
                    index = count
                words = tuple(int(state[i:i + 8], 16) for i in range(0, len(state), 8))
                values = (*words, index)
            else:
                values = _seed_state(to_int(seed))
            generator.setstate((3, values, None))
        this.set("_generator", generator)
        this.set("_fresh", fresh)

    def _serialize(this, args):
        generator = this.get("_generator")
        if generator is None:
            return NULL
        *words, index = generator.getstate()[1]
        result = TjsObject()
        result.set("state", "".join(format(word, "08x") for word in words))
        result.set("left", count + 1 - index)
        result.set("next", 0 if this.get("_fresh") else index)
        return result

    def _bits(this, width):
        generator = this.get("_generator")
        if generator is None:
            return 0
        value = generator.getrandbits(width)
        this.set("_fresh", False)
        return value

    def _random64(this, args):
        value = _bits(this, 64)
        return value if value < 1 << 63 else value - (1 << 64)

    cls.methods.update({
        "RandomGenerator": _fn("RandomGenerator", _randomize),
        "finalize": _empty_method("finalize"),
        "randomize": _fn("randomize", _randomize),
        "serialize": _fn("serialize", _serialize),
        "random": _fn("random", lambda t, a: (_bits(t, 64) & ((1 << 52) - 1)) / (1 << 52)),
        "random32": _fn("random32", lambda t, a: _bits(t, 32)),
        "random63": _fn("random63", lambda t, a: _bits(t, 64) & ((1 << 63) - 1)),
        "random64": _fn("random64", _random64),
    })
    return cls


# ============================================================================
# Debug
# ============================================================================


def _make_debug(interp, backend):
    cls = NativeClass("Debug")
    windows = backend.legacy_windows
    add_debug_windows(cls, windows)
    system = interp.get_global("System")
    argument = interp.get_member(system, "getArgument")
    windows.debug_enabled = argument.call(interp, system, ["-debugwin"]) != "no"

    def _ctor(this, args):
        for name, member in cls.members.items():
            if this.props.get(name) is member:
                this.props.pop(name)

    cls.methods["Debug"] = _fn("Debug", _ctor)
    cls.methods["finalize"] = _empty_method("finalize")

    newline = "\r\n"
    logs = deque()
    important_logs = []
    handlers = []
    delivering = False
    writing = False
    write_failed = False
    destination = backend.get_data_path()
    location = _file_storage_name(destination).rstrip("/") + "/"
    options = {"logToFileOnError": True, "clearLogFileOnError": False}

    def _write_log(text, clear=False):
        nonlocal write_failed
        if write_failed:
            return
        try:
            backend.write_debug_log(os.path.join(destination, "krkr.console.log"), text, clear=clear)
        except (KeyError, OSError, ValueError):
            write_failed = True

    def _record(message, important):
        nonlocal delivering
        timestamp = time.strftime("%H:%M:%S")
        line = timestamp + " " + message
        logs.append(line)
        if len(logs) >= 2148:
            for _ in range(100):
                logs.popleft()
        if important:
            important_logs.append(timestamp + " ! " + message + newline)

        windows.log_changed()

        if handlers and not delivering:
            delivering = True
            try:
                for index, handler in enumerate(handlers):
                    if handler is not None:
                        try:
                            handler.call(interp, None, [line])
                        except Exception:
                            handlers[index] = None
                            raise
            finally:
                delivering = False
                handlers[:] = [handler for handler in handlers if handler is not None]
        if writing:
            _write_log(line + newline)

    backend.script_log_listener = _record

    def _message(this, args, *, important=False):
        if not args:
            raise TjsRuntimeError("Debug.message and Debug.notice require a message")
        backend.log(", ".join(map(to_str, args)), important=important)

    def _set_handler(this, args, *, add):
        if not args or (not isinstance(args[0], (TjsObject, TjsClass)) and not hasattr(args[0], "call")):
            raise TjsRuntimeError("Debug logging handler requires an object")
        callback = args[0]
        if not hasattr(callback, "call"):
            return
        for index, handler in enumerate(handlers):
            if handler is not None and strict_equal(callback, handler):
                if not add:
                    handlers[index] = None
                    if not delivering:
                        handlers.pop(index)
                return
        if add:
            handlers.append(callback)

    def _get_last_log(this, args):
        count = (to_int(args[0]) & 0xffffffff) if args else 2148
        if not count:
            return ""
        return "".join(line + newline for line in list(logs)[-count:])

    def _set_location(this, args):
        nonlocal destination, location, write_failed
        path = to_str(args[0]).replace("\\", "/")
        if path.startswith("file://./"):
            path = path[9:]
            if os.name == "nt" and len(path) >= 2 and path[1] == "/":
                path = path[0] + ":" + path[1:]
            elif os.name != "nt":
                path = "/" + path
        if not path or "://" in path or ">" in path:
            raise TjsRuntimeError("Invalid Debug.logLocation: " + to_str(args[0]))
        destination = os.path.abspath(os.path.join(backend.get_exe_path(), path))
        location = _file_storage_name(destination) + ("/" if path.endswith("/") else "")
        write_failed = False

    def _start_log(this, args):
        nonlocal writing
        if writing:
            return
        header = newline + "-" * 78 + newline
        header += "Logging to " + os.path.join(destination, "krkr.console.log") + " started on " + time.strftime("%c") + newline
        header += "".join(important_logs) + newline + "-" * 78 + newline
        _write_log(header + _get_last_log(None, [100]), clear=to_bool(_arg(args, 0)))
        writing = True

    def _log_error(this, args):
        if options["logToFileOnError"]:
            _start_log(this, [options["clearLogFileOnError"]])

    def _console_execute(source):
        try:
            value = interp.eval_source(source, "<debug console>")
            backend.log(to_str(value))
        except Exception as error:
            value = getattr(error, "value", None)
            message = value.get("message") if isinstance(value, TjsObject) else None
            backend.log("Debug console: " + (to_str(message) if message is not None else str(error)))

    windows.get_log = lambda: _get_last_log(None, [250])
    windows.evaluate = _console_execute

    cls.static_methods.update({
        "message": _fn("message", _message),
        "notice": _fn("notice", lambda t, a: _message(t, a, important=True)),
        "logAsError": _fn("logAsError", _log_error),
        "logAsWarning": _fn("logAsWarning", lambda t, a: None),
        "addLoggingHandler": _fn("addLoggingHandler", lambda t, a: _set_handler(t, a, add=True)),
        "removeLoggingHandler": _fn("removeLoggingHandler", lambda t, a: _set_handler(t, a, add=False)),
        "startLogToFile": _fn("startLogToFile", _start_log),
        "getLastLog": _fn("getLastLog", _get_last_log),
    })
    cls.members["logLocation"] = GlobalProperty(_fn("getLogLocation", lambda t, a: location),
                                                _fn("setLogLocation", _set_location))
    for prop in options:
        cls.members[prop] = GlobalProperty(_fn("(getter)", lambda t, a, key=prop: int(options[key])),
                                           _fn("(setter)", lambda t, a, key=prop: options.__setitem__(key, to_bool(a[0]))))
    return cls


# ============================================================================
# Exception
# ============================================================================


def _make_exception_class():
    cls = TjsClass("Exception")

    def _ctor(this, args):
        for index, name in enumerate(("message", "trace")):
            value = _arg(args, index)
            this.set(name, "" if value is None else value)

    cls.methods["Exception"] = NativeFunction("Exception", _ctor)

    def _finalize(this, args):
        return None

    cls.methods["finalize"] = NativeFunction("finalize", _finalize)
    return cls


# ============================================================================
# Date
# ============================================================================


def _make_date_class():
    cls = TjsClass("Date")
    cls.methods["finalize"] = _empty_method("finalize")

    def _timestamp(parts, is_dst):
        try:
            timestamp = int(time.mktime((*parts, 0, 0, is_dst)))
        except (OverflowError, OSError, ValueError) as error:
            raise TjsRuntimeError("Date timestamp is out of range") from error
        if timestamp == -1:
            raise TjsRuntimeError("Date timestamp is out of range")
        return timestamp

    def _parse_date(text):
        if not isinstance(text, str) or ":" not in text:
            raise TjsRuntimeError("Invalid Date format")
        numeric = re.fullmatch(
            r"\s*(\d+)[/-](\d+)[/-](\d+)\s+(\d+):(\d+)(?::(\d+)(?:\.\d+)?)?"
            r"\s*(AM|PM)?\s*(GMT|UTC|JST|UT)?\s*([+-]\d{1,4})?\s*(?:\([^)]*\))?\s*",
            text, re.IGNORECASE)
        if numeric:
            year, month, day, hour, minute, second, ampm, zone, offset = numeric.groups()
            parts = [int(part or 0) for part in (year, month, day, hour, minute, second)]
            if ampm and ampm.upper() == "PM":
                parts[3] += 12
            if zone is None and offset is None:
                return _timestamp(parts, 0)
            seconds_east = 9 * 3600 if zone and zone.upper() == "JST" else 0
            if offset is not None:
                hours, minutes = divmod(abs(int(offset)), 100)
                seconds_east += (hours * 3600 + minutes * 60) * (-1 if offset.startswith("-") else 1)
            return _timestamp(parts, 0) - time.timezone - seconds_east
        parsed = parsedate_tz(text)
        if parsed is None:
            raise TjsRuntimeError("Invalid Date format")
        seconds_east = parsed[9]
        if not seconds_east and not re.search(r"(?:\b(?:UT|UTC|GMT|[A-Z]{1,3})\b|[+-]\d{4})(?:\s*\([^)]*\))?\s*$", text):
            return _timestamp(parsed[:6], 0)
        return _timestamp(parsed[:6], 0) - time.timezone - seconds_east

    def _ctor(this, args):
        if not args:
            this.set("_time", int(time.time()))
        elif isinstance(args[0], str):
            this.set("_time", _parse_date(args[0]))
        else:
            defaults = (0, 0, 1, 0, 0, 0)
            parts = [to_int(value) if (value := _arg(args, i)) is not None else default
                     for i, default in enumerate(defaults)]
            parts[1] += 1
            this.set("_time", _timestamp(parts, 0))

    def _parse(this, args):
        if not args:
            raise TjsRuntimeError("Date.parse requires a date string")
        this.set("_time", _parse_date(args[0]))

    def _set_time(this, args):
        if not args:
            raise TjsRuntimeError("Date.setTime requires a timestamp in milliseconds")
        milliseconds = to_int(args[0])
        seconds = abs(milliseconds) // 1000
        this.set("_time", -seconds if milliseconds < 0 else seconds)

    def _local_time(this):
        try:
            return time.localtime(this.get("_time"))
        except (OSError, OverflowError, ValueError) as exc:
            raise TjsRuntimeError("Date timestamp is out of range") from exc

    cls.methods["Date"] = _fn("Date", _ctor)
    cls.methods["parse"] = _fn("parse", _parse)
    cls.methods["setTime"] = _fn("setTime", _set_time)
    cls.methods["getTime"] = _fn("getTime", lambda t, a: t.get("_time") * 1000)
    cls.methods["getTimezoneOffset"] = _fn("getTimezoneOffset", lambda t, a: int(time.timezone / 60))

    def _setter(name, index):
        def set_part(this, args):
            if not args:
                raise TjsRuntimeError("Date.%s requires a value" % name)
            old = _local_time(this)
            parts = list(old[:6])
            parts[index] = to_int(args[0]) + (1 if index == 1 else 0)
            this.set("_time", _timestamp(parts, old.tm_isdst))
        return _fn(name, set_part)

    for index, name in enumerate(("setYear", "setMonth", "setDate", "setHours", "setMinutes", "setSeconds")):
        cls.methods[name] = _setter(name, index)
    for name, field in (("getYear", "tm_year"), ("getDate", "tm_mday"),
                        ("getHours", "tm_hour"), ("getMinutes", "tm_min"),
                        ("getSeconds", "tm_sec")):
        cls.methods[name] = _fn(name, lambda t, a, field=field: getattr(_local_time(t), field))
    cls.methods["getMonth"] = _fn("getMonth", lambda t, a: _local_time(t).tm_mon - 1)
    cls.methods["getDay"] = _fn("getDay", lambda t, a: (_local_time(t).tm_wday + 1) % 7)
    return cls


def _make_regexp(interp):
    cls = NativeClass("RegExp")
    cls.fields.update(dict.fromkeys(("_start", "_index", "_lastIndex"), 0))
    cls.fields.update(dict.fromkeys(("_input", "_lastMatch", "_lastParen", "_leftContext", "_rightContext"), ""))
    last = None

    def _compile(this, args):
        if not args:
            raise TjsRuntimeError("RegExp.compile requires a pattern")
        pattern = to_str(args[0])
        flags = to_str(_arg(args, 1)).partition("/")[0]
        this.set("_compiled", None)
        try:
            compiled = re.compile(pattern, re.IGNORECASE if "i" in flags else 0)
        except re.error as error:
            raise TjsRuntimeError("Invalid regular expression: %s" % error) from error
        this.set("_compiled", compiled)
        this.set("_global", "g" in flags)

    def _compile_literal(this, args):
        value = to_str(args[0]) if len(args) == 1 else ""
        flags, separator, pattern = value[2:].partition("/")
        if not value.startswith("//") or not separator:
            raise TjsRuntimeError("Invalid RegExp literal")
        _compile(this, [pattern, flags])

    def _constructor(this, args):
        if args:
            _compile(this, args)

    def _search(this, text):
        compiled = this.get("_compiled")
        if compiled is None:
            raise TjsRuntimeError("RegExp has no compiled pattern")
        return next((match for match in compiled.finditer(text) if match.start() != match.end()), None)

    def _captures(match):
        return TjsArray([match[0], *match.groups("")] if match is not None else ())

    def _match(this, args, update=False):
        nonlocal last
        if not args:
            raise TjsRuntimeError("RegExp requires an input string")
        text = to_str(args[0])
        units = _utf16_units(text)
        start = this.get("_start")
        tail = _join_utf16_units(units[start:])
        match = _search(this, tail) if tail else None
        captures = _captures(match)
        if not update:
            return captures
        last = this
        this.set("_matches", captures)
        this.set("_input", text)
        if match is None:
            this.set("_index", start)
            this.set("_lastIndex", start)
            this.set("_lastMatch", "")
            this.set("_lastParen", "")
            this.set("_leftContext", _join_utf16_units(units[:start]))
        else:
            offset = len(_utf16_units(tail[:match.start()]))
            end = start + len(_utf16_units(tail[:max(match.end(i) for i in range(len(captures.items)))]))
            # The native index field exposes Oniguruma's byte offset, unlike lastIndex.
            this.set("_index", start + 2 * offset)
            this.set("_lastIndex", end)
            this.set("_lastMatch", captures.items[0])
            this.set("_lastParen", captures.items[-1])
            this.set("_leftContext", _join_utf16_units(units[:start + offset]))
            this.set("_rightContext", _join_utf16_units(units[end:]))
            if this.get("_global"):
                this.set("_start", end)
        return captures

    def _split(this, args):
        if not args:
            raise TjsRuntimeError("RegExp.split requires an input string")
        tail = to_str(args[0])
        purge = to_bool(_arg(args, 2))
        fields = []
        match = _search(this, tail)
        if match is None:
            return TjsArray([tail])
        while match is not None:
            field = tail[:match.start()]
            if field or not purge:
                fields.append(field)
            tail = tail[match.end():]
            match = _search(this, tail) if tail else None
        if tail or not purge:
            fields.append(tail)
        return TjsArray(fields)

    def _replace(this, args):
        if len(args) < 2:
            raise TjsRuntimeError("RegExp.replace requires an input string and a replacement")
        tail, repl = to_str(args[0]), args[1]
        parts = []
        while tail and (match := _search(this, tail)) is not None:
            parts.append(tail[:match.start()])
            if hasattr(repl, "call"):
                parts.append(to_str(repl.call(interp, this, [_captures(match)])))
            elif isinstance(repl, TjsObject):
                raise TjsRuntimeError("RegExp replacement object must be callable")
            else:
                parts.append(to_str(repl))
            tail = tail[match.end():]
            if not this.get("_global"):
                break
        parts.append(tail)
        return "".join(parts)

    methods = {
        "RegExp": _constructor, "compile": _compile, "_compile": _compile_literal,
        "match": _match, "exec": lambda t, a: _match(t, a, True),
        "test": lambda t, a: int(bool(_match(t, a, True).items)),
        "replace": _replace, "split": _split, "finalize": lambda t, a: None,
    }
    cls.methods.update((name, _fn(name, fn)) for name, fn in methods.items())
    for name in ("matches", "start", "index", "lastIndex", "input", "lastMatch",
                 "lastParen", "leftContext", "rightContext"):
        cls.properties[name] = _fn("(getter)", lambda t, a, key="_" + name: t.get(key)), None
    cls.properties["start"] = cls.properties["start"][0], _fn(
        "(setter)", lambda t, a: t.set("_start", to_int(a[0]) & 0xffffffff))
    cls.members["last"] = GlobalProperty(_fn("(getter)", lambda t, a: last), None)
    return cls


# ============================================================================
# Register core bindings.
# ============================================================================


def install_core(interp, backend):
    """Install the core KiriKiri globals and native classes."""
    for name, value in KRKRZ_CONSTANTS.items():
        interp.set_global(name, value)
    interp.set_global("System", _make_system(interp, backend))
    for name, code in {"LBUTTON": 1, "RBUTTON": 2, "MBUTTON": 4, "BACK": 8,
                       "TAB": 9, "RETURN": 13, "SHIFT": 16, "CONTROL": 17,
                       "MENU": 18, "ESCAPE": 27, "SPACE": 32, "PRIOR": 33,
                       "NEXT": 34, "END": 35, "HOME": 36, "LEFT": 37, "UP": 38,
                       "RIGHT": 39, "DOWN": 40, "INSERT": 45, "DELETE": 46,
                       "PADLEFT": 0x1b5, "PADUP": 0x1b6, "PADRIGHT": 0x1b7,
                       "PADDOWN": 0x1b8, "PADANY": 0x1df,
                       **{"F%d" % i: 111 + i for i in range(1, 25)},
                       **{"PAD%d" % i: 0x1bf + i for i in range(1, 11)},
                       **{chr(i): i for i in range(48, 58)},
                       **{chr(i): i for i in range(65, 91)}}.items():
        interp.set_global("VK_" + name, code)
    for bit, name in enumerate(("Shift", "Alt", "Ctrl", "Left", "Right", "Middle", "Double", "Repeat")):
        interp.set_global("ss" + name, 1 << bit)
    for code, name in enumerate(("Left", "Right", "Middle", "X1", "X2")):
        interp.set_global("mb" + name, code)
    interp.set_global("Storages", _make_storages(interp, backend))
    interp.set_global("Scripts", _make_scripts(interp, backend))
    interp.set_global("Dictionary", _make_dictionary(backend))

    def _array_member(name):
        def invoke(this, args):
            if not isinstance(this, TjsArray):
                raise TjsRuntimeError("Array.%s requires an Array receiver" % name)
            return interp.get_member(this, name).call(interp, this, args)
        return _fn(name, invoke)

    array_members = {name: _array_member(name) for name in (
        "load", "save", "loadStruct", "saveStruct", "assign", "assignStruct", "clear",
        "split", "join", "sort", "reverse", "add", "push", "pop", "shift", "unshift",
        "find", "insert", "remove", "erase", "pack",
    )}
    interp.set_global("Array", NativeArrayClass(array_members))

    def _split_array(this, args):
        if len(args) < 2:
            raise TjsRuntimeError("Array.split requires a delimiter and a string")
        pattern, text = args[:2]
        purge = to_bool(_arg(args, 3))
        if interp.binop("T_INSTANCEOF", pattern, "RegExp"):
            split = interp.get_member(pattern, "split")
            fields = split.call(interp, pattern, [text, None, purge]).items
        else:
            text = _utf16_units(to_str(text)).partition("\0")[0]
            delimiters = _utf16_units(to_str(pattern)).partition("\0")[0]
            parts = re.split("[" + re.escape(delimiters) + "]", text) if delimiters else [text]
            fields = [_join_utf16_units(field) for field in parts if field or not purge]
        this.items[:] = fields
        return this

    def _load_array(this, args):
        name = to_str(_arg(args, 0))
        if backend.host_storage_unavailable(name):
            return this
        data = _read_binary_structure(backend, name, _arg(args, 1))
        if not isinstance(data, TjsArray):
            raise TjsRuntimeError("Expected a TJS Array: %s" % name)
        this.items[:] = data.items
        return this

    def _save_array(this, args):
        name = to_str(_arg(args, 0))
        if backend.host_storage_unavailable(name):
            return this
        if "b" in to_str(_arg(args, 1)):
            raw = write_structure(this)
        else:
            raw = _to_tjs_literal(_to_plain(this)).encode("utf-8")
        _write_storage(backend, name, raw, _arg(args, 1))
        return this

    def _assign_array_struct(this, args):
        source = _arg(args, 0)
        if not isinstance(source, TjsArray):
            raise TjsRuntimeError("Array.assignStruct requires an Array")
        this.items[:] = _copy_structure(source, set()).items

    def _load_lines(this, args):
        name = to_str(_arg(args, 0))
        if backend.host_storage_unavailable(name):
            return this
        text = _decode_tjs(_read_storage(backend, name, _arg(args, 1)),
                           getattr(backend, "text_encoding", "auto"))
        lines = re.split(r"\r\n|\r|\n", text.partition("\0")[0])
        if lines[-1] == "":
            lines.pop()
        this.items[:] = lines
        return this

    def _save_lines(this, args):
        name = to_str(_arg(args, 0))
        if backend.host_storage_unavailable(name):
            return this
        text = "".join((to_str(item) if isinstance(item, (str, int, float)) else "") + "\r\n"
                       for item in this.items)
        mode = to_str(_arg(args, 1))
        _write_storage(backend, name, _encode_storage_text(text, mode), mode)
        return this

    interp.array_methods.update(load=_fn("load", _load_lines), save=_fn("save", _save_lines),
                                loadStruct=_fn("loadStruct", _load_array),
                                saveStruct=_fn("saveStruct", _save_array),
                                assignStruct=_fn("assignStruct", _assign_array_struct),
                                pack=_fn("pack", lambda t, a: pack(t.items, a)),
                                split=_fn("split", _split_array))
    interp.set_global("Math", _make_math(interp, backend))
    interp.set_global("Debug", _make_debug(interp, backend))
    interp.set_global("Exception", _make_exception_class())
    interp.set_global("Date", _make_date_class())

    # ---------------- Clipboard ----------------
    clip_cls = NativeClass("Clipboard")
    clip_cls.methods["Clipboard"] = _empty_method("Clipboard")
    clip_cls.methods["finalize"] = _empty_method("finalize")

    clipboard_text = None

    def _clip_get(this, args):
        if clipboard_text is not None:
            return clipboard_text
        try:
            return backend.get_clipboard_text()
        except Exception:
            return None

    def _clip_set(this, args):
        nonlocal clipboard_text
        v = to_str(_arg(args, 0, ""))
        try:
            backend.put_clipboard_text(v)
        except Exception:
            clipboard_text = v
        else:
            clipboard_text = None

    def _clip_has_format(this, args):
        if not args:
            raise TjsRuntimeError("Clipboard.hasFormat requires a format")
        return int(to_int(args[0]) == 1 and _clip_get(this, args) is not None)

    clip_cls.static_methods["hasFormat"] = _fn("hasFormat", _clip_has_format)
    clip_cls.static_properties["asText"] = GlobalProperty(
        _fn("(getter)", _clip_get), _fn("(setter)", _clip_set))
    clip_cls.static_properties["text"] = GlobalProperty(
        _fn("(getter)", lambda t, a: _clip_get(t, a) or ""), _fn("(setter)", _clip_set))
    interp.set_global("Clipboard", clip_cls)

    interp.set_global("RegExp", _make_regexp(interp))
    return interp
