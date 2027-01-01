# -*- coding: utf-8 -*-
"""Host backends for KiriKiri storage, system, media, and script bindings.

FileBackend uses local files, RenpyBackend integrates with Ren'Py,
and MockBackend records calls for tests. GUI and media overlay state
are handled by the native GUI bindings.
"""

import ntpath
import os
import posixpath
import re
import stat
import sys
from codecs import BOM_UTF16_LE
from contextlib import contextmanager, suppress
from functools import cached_property
from hashlib import sha256
from io import BytesIO
from shutil import copyfileobj
from tempfile import mkstemp
from threading import RLock
from unicodedata import normalize as unicode_normalize

from ..utils.script_fix import TLG_EXTS, VIDEO_UNSUPPORTED_EXTS, png_storage_name
from ..utils.text import decode_text
from ..utils.xp3 import normalize_archive_name
from ..utils.xp3_layout import ARCHIVE_LAYOUT_FILENAME, archive_directory, load_archive_layout

from .interp import (
    Interpreter, NativeObject, NativeFunction, TjsArray, TjsObject,
    to_str, to_bool, to_num,
)
from .resource_catalog import CandidatePlans, asset_loadable, can_index_loose_files, register_plain_asset_callback
from .keyboard import MODIFIER_KEYS
from .save_overlay_index import SaveOverlayIndex

__all__ = [
    "Backend", "FileBackend", "MockBackend", "RenpyBackend",
    "install_native",
]


@contextmanager
def _atomic_storage_output(path):
    fd, temp = mkstemp(prefix=".rpkrkr-", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w+b") as stream:
            yield stream
        os.replace(temp, path)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temp)


def local_file_storage(name):
    """Decode KRKRZ's file storage name for an absolute host path."""
    prefix = "file://./"
    if not name.startswith(prefix):
        if os.name == "nt" and name.startswith("file://"):
            server, _, path = name[7:].partition("/")
            if server not in ("", ".", "..") and path and "/" in path:
                return os.path.normpath("//" + server + "/" + path)
        return None
    path = name[len(prefix):]
    if os.name == "nt":
        if len(path) < 2 or path[1] != "/" or path[0].lower() not in "abcdefghijklmnopqrstuvwxyz":
            return None
        return os.path.normpath(path[0] + ":" + path[1:])
    return os.path.normpath("/" + path)


# ============================================================================
# Backend interface.
# ============================================================================


def _storage_children(prefix, paths, name):
    entries = {}
    for path in paths:
        if path.startswith(prefix):
            child, separator, _ = path[len(prefix):].partition("/")
            if child:
                entries.setdefault(child, child + separator)
    if prefix and not entries:
        raise FileNotFoundError(name)
    return list(entries.values())


_XP3_DELIMITER = re.compile(r"\.(?:xp3|exe)([>#])", re.IGNORECASE)


def archive_storage_parts(name):
    """Split a KiriKiri archive storage name at its archive delimiter."""
    if isinstance(name, str):
        match = _XP3_DELIMITER.search(name)
        if match is not None:
            return name[:match.start(1)], name[match.end(1):]


def _absolute_storage_name(name):
    return name.startswith("/") or name.lower().startswith("file://") or bool(ntpath.splitdrive(name)[0])


def _resource_index_key(name):
    return unicode_normalize("NFC", name.lower())


class Backend:
    """Base class for host services supplied to the TJS runtime."""

    text_encoding = "auto"

    def get_os_name(self):
        if os.name == "nt":
            return "Windows"
        return {"darwin": "macOS", "linux": "Linux", "android": "Android",
                "ios": "iOS", "emscripten": "Web"}.get(sys.platform, sys.platform)

    def supports_desktop_host(self):
        return self.get_os_name() in ("Windows", "macOS", "Linux")

    def supports_windows_host(self):
        return os.name == "nt" and self.get_os_name() == "Windows" and self.supports_desktop_host()

    def host_storage_unavailable(self, name):
        """Whether a storage name requests a host path this backend cannot access."""
        return False

    def select_file(self, options):
        return None

    def input_string(self, options):
        return None

    def supports_portable_dialog(self):
        return False

    def show_portable_dialog(self, dialog):
        return None

    @cached_property
    def portable_dialog_windows(self):
        return []

    def supports_portable_modeless(self):
        return False

    def portable_dialog_changed(self):
        pass

    def raise_portable_dialog(self, dialog):
        if self.portable_dialog_windows and self.portable_dialog_windows[-1] is dialog:
            return
        if dialog in self.portable_dialog_windows:
            self.portable_dialog_windows.remove(dialog)
        self.portable_dialog_windows.append(dialog)
        self.portable_dialog_changed()

    def remove_portable_dialog(self, dialog):
        if dialog in self.portable_dialog_windows:
            self.portable_dialog_windows.remove(dialog)
            self.portable_dialog_changed()

    def select_font(self, options, fonts):
        return None

    @cached_property
    def legacy_windows(self):
        from .legacy_windows import LegacyWindows

        return LegacyWindows(self.legacy_window_changed)

    def legacy_window_changed(self):
        pass

    def popup_menu(self, options):
        return 0

    def menu_handle(self, command, entries):
        return 0

    def refresh_menu(self, command, entries):
        pass

    def release_menu(self, command):
        pass

    def get_clipboard_text(self):
        raise NotImplementedError

    def put_clipboard_text(self, text):
        raise NotImplementedError

    # Storage.

    @property
    def plugin_storage_media(self):
        return self.__dict__.setdefault("_plugin_storage_media", {})

    @staticmethod
    def plugin_storage_scheme(name):
        if isinstance(name, str) and "://" in name:
            scheme = name.partition("://")[0].lower()
            if scheme not in ("file", "zip") and scheme.isascii() and scheme.isalpha():
                return scheme

    def plugin_medium(self, name):
        scheme = self.plugin_storage_scheme(name)
        if scheme is not None:
            medium = self.plugin_storage_media.get(scheme)
            if medium is None:
                raise FileNotFoundError(name)
            return medium

    def storage_exists(self, name):
        raise NotImplementedError

    def storage_read(self, name):
        raise NotImplementedError

    def storage_open(self, name):
        return BytesIO(self.storage_read(name))

    def mounted_zip_entry(self, name):
        if not self.is_zip_storage(name):
            return None
        domain, _, entry = name[6:].replace("\\", "/").partition("/")
        mount = getattr(self, "zip_mounts", {}).get(domain.casefold())
        if mount is None:
            return None
        info = mount[1].get(entry.casefold())
        return (mount[0], info) if info is not None else None

    @staticmethod
    def is_zip_storage(name):
        return isinstance(name, str) and name[:6].lower() == "zip://"

    def zip_directory(self, name):
        domain, _, directory = name[6:].replace("\\", "/").partition("/")
        mount = getattr(self, "zip_mounts", {}).get(domain.casefold())
        if mount is None:
            raise FileNotFoundError(name)
        directory = directory.casefold().rstrip("/")
        return _storage_children(directory + "/" if directory else "", mount[1], name)

    def storage_write(self, name, data):
        raise NotImplementedError

    @contextmanager
    def storage_output(self, name):
        """Open a seekable binary output and publish it when the context succeeds."""
        with BytesIO() as stream:
            yield stream
            self.storage_write(name, stream.getvalue())

    @contextmanager
    def storage_update(self, name, offset):
        """Update an existing file without truncating bytes outside the write."""
        medium = self.plugin_medium(name)
        if medium is not None:
            with medium.update(name, offset) as output:
                yield output
            return
        with self.storage_output(name) as output:
            with self.storage_open(name) as source:
                copyfileobj(source, output, 1024 * 1024)
            output.seek(offset)
            yield output

    def storage_has_game_file(self, name):
        return False

    def storage_move_game_file(self, source, destination, *, replace=False):
        return False

    def storage_delete(self, name):
        raise NotImplementedError

    def storage_list(self, pattern):
        return []

    def storage_directory(self, name):
        """List direct children, using a trailing slash for directories."""
        raise FileNotFoundError(name)

    def storage_local_path(self, name, *, writable=False):
        """Find the host path when the backend exposes a local file."""
        return None

    def prepare_local_destination(self, name, path):
        pass

    def normalize_auto_path(self, name):
        name = name.replace("\\", "/")
        if name and not name.endswith(("/", ">")):
            name += "/"
        return name

    def add_auto_path(self, name):
        path = self.normalize_auto_path(name)
        paths = self.__dict__.setdefault("auto_paths", [])
        if path and path not in paths:
            paths.append(path)

    def remove_auto_path(self, name):
        path = self.normalize_auto_path(name)
        paths = self.__dict__.setdefault("auto_paths", [])
        if path in paths:
            paths.remove(path)

    def placed_storage(self, name):
        return self.find_storage(name)

    def find_storage(self, name):
        scheme = self.plugin_storage_scheme(name)
        if scheme is not None:
            medium = self.plugin_storage_media.get(scheme)
            return name if medium is not None and medium.exists(name) else None
        if isinstance(name, str):
            png = png_storage_name(name, tlg_only=True)
            if png != name:
                path = self.find_storage(png)
                if path is not None:
                    return path
        if self.is_zip_storage(name):
            return name if self.mounted_zip_entry(name) is not None else None
        return self._find_storage(name)

    def _find_storage(self, name):
        for candidate in (name, *(path + name for path in getattr(self, "auto_paths", ()))):
            if self.storage_exists(candidate):
                return candidate
        return None

    # Video.

    def play_movie(self, name):
        """Play a video and return whether the request was handled."""
        raise NotImplementedError

    def stop_movie(self):
        pass

    # Save data.

    def save_slot(self, slot, data):
        raise NotImplementedError

    def load_slot(self, slot):
        raise NotImplementedError

    # Other host services.

    def log(self, message, *, important=False):
        listener = getattr(self, "script_log_listener", None)
        if listener is not None:
            listener(to_str(message), important)

    def write_debug_log(self, path, text, *, clear=False):
        data = b""
        if not clear and self.storage_exists(path):
            data = self.storage_read(path)
        self.storage_write(path, (data or BOM_UTF16_LE) + text.encode("utf-16-le", "surrogatepass"))

    def write_diagnostic_dump(self, name, data):
        self.storage_write(os.path.join(self.get_data_path(), name), data)

    def get_title(self):
        return ""

    def get_exe_path(self):
        return os.getcwd()

    def get_host_working_directory(self):
        return self.get_exe_path()

    def get_data_path(self):
        return os.path.join(self.get_exe_path(), "savedata", "")

    def get_personal_path(self):
        return os.path.expanduser("~")

    def get_saved_games_path(self):
        if not self.supports_windows_host():
            return self.get_personal_path()

        import ctypes
        from ctypes import wintypes
        from uuid import UUID

        folder_id = UUID("4c5c32ff-bb9d-43b0-b5b4-2d72e54eaaa4")
        guid = (ctypes.c_ubyte * 16).from_buffer_copy(folder_id.bytes_le)
        path = ctypes.c_void_p()
        get_folder = ctypes.windll.shell32.SHGetKnownFolderPath
        get_folder.argtypes = (ctypes.c_void_p, wintypes.DWORD, wintypes.HANDLE,
                               ctypes.POINTER(ctypes.c_void_p))
        get_folder.restype = ctypes.c_long
        free = ctypes.windll.ole32.CoTaskMemFree
        free.argtypes = (ctypes.c_void_p,)
        free.restype = None
        try:
            if get_folder(guid, 0, None, ctypes.byref(path)) != 0 or not path.value:
                return ""
            return ctypes.wstring_at(path.value)
        finally:
            free(path)

    def get_touch_devices(self):
        if not self.supports_windows_host():
            return 0

        import ctypes

        user32 = ctypes.windll.user32
        td_mask = 0xCF  # The KRKRZ touch and pen bits use the Windows digitizer values.
        devices = (user32.GetSystemMetrics(94) & td_mask  # SM_DIGITIZER
                   if hasattr(user32, "RegisterTouchWindow") else 0)
        if user32.GetSystemMetrics(19):  # SM_MOUSEPRESENT
            devices |= 0x100
            if user32.GetSystemMetrics(75):  # SM_MOUSEWHEELPRESENT
                devices |= 0x200
        return devices


class FileBackend(Backend):
    """Local filesystem backend for extracted projects and tests."""

    def __init__(self, root, movie_player=None, save_root=None):
        self.root = os.path.abspath(root)
        #: Redirect saves to a writable root when one is configured.
        self.save_root = os.path.abspath(save_root) if save_root else None
        self.movie_player = movie_player
        self.movies_played = []

    @staticmethod
    def _norm(name):
        name = to_str(name).replace("\\", "/")
        return (local_file_storage(name) or name).replace("\\", "/")

    def _is_absolute(self, name):
        return name.startswith("/") or (len(name) > 1 and name[1] == ":")

    def _game_path(self, name):
        """Resolve a storage path relative to the game directory."""
        name = name.lstrip("/")
        p = os.path.abspath(os.path.join(self.root, name))
        if not (p == self.root or p.startswith(self.root + os.sep)):
            raise ValueError("非法存储路径: %s" % name)
        return p

    def get_data_path(self):
        return os.path.join(self.root, "savedata", "")

    def get_exe_path(self):
        return self.root

    def write_debug_log(self, path, text, *, clear=False):
        _write_debug_log_file(self._path(path), text, clear)

    def _save_path(self, name):
        """Redirect savedata paths to the configured save root.
        KAG may supply an absolute storage location containing the savedata component.
        """
        if self.save_root is None:
            return None
        n = name.replace("\\", "/")
        marker = "/savedata/"
        low = n.lower()
        idx = low.find(marker)
        if idx >= 0:
            rest = n[idx + len(marker):]
        else:
            n2 = n.lstrip("/")
            if n2.lower().startswith("savedata/"):
                rest = n2[len("savedata/"):]
            else:
                return None
        p = os.path.abspath(os.path.join(self.save_root, rest.lstrip("/")))
        if not (p == self.save_root or p.startswith(self.save_root + os.sep)):
            raise ValueError("非法存档路径: %s" % name)
        return p

    def _path(self, name):
        name = self._norm(name)
        sp = self._save_path(name)
        if sp is not None:
            return sp
        # KAG can pass an absolute saveDataLocation.
        if self._is_absolute(name):
            return os.path.normpath(name)
        sp = self._save_path(name)
        if sp is not None:
            return sp
        return self._game_path(name)

    def _read_paths(self, name):
        """Resolve reads against the writable save root before checking the game files."""
        name = self._norm(name)
        out = []
        sp = self._save_path(name)
        if sp is not None:
            out.append(sp)
        if self._is_absolute(name):
            ap = os.path.normpath(name)
            if ap not in out:
                out.append(ap)
            return out
        if sp is not None:
            out.append(sp)
        try:
            gp = self._game_path(name)
            if gp not in out:
                out.append(gp)
        except ValueError:
            pass
        return out

    def storage_exists(self, name):
        if self.is_zip_storage(name) or self.plugin_storage_scheme(name):
            return self.find_storage(name) is not None
        for p in self._read_paths(name):
            if os.path.isfile(p):
                return True
        return False

    def storage_directory(self, name):
        medium = self.plugin_medium(name)
        if medium is not None:
            return medium.directory(name)
        if self.is_zip_storage(name):
            return self.zip_directory(name)
        entries = {}
        found = False
        for path in self._read_paths(name):
            if os.path.isdir(path):
                found = True
                with os.scandir(path) as children:
                    for child in children:
                        entries.setdefault(child.name, child.name + ("/" if child.is_dir() else ""))
        if not found:
            raise FileNotFoundError(name)
        return list(entries.values())

    def storage_local_path(self, name, *, writable=False):
        if self.plugin_storage_scheme(name):
            return None
        return self._path(name)

    def storage_read(self, name):
        with self.storage_open(name) as stream:
            return stream.read()

    def storage_open(self, name):
        medium = self.plugin_medium(name)
        if medium is not None:
            return medium.open(name)
        mounted = self.mounted_zip_entry(name)
        if mounted is not None:
            return mounted[0].open(mounted[1])
        last = None
        for p in self._read_paths(name):
            try:
                return open(p, "rb")
            except OSError as e:
                last = e
        # Use Ren'Py's loader for assets available only inside an archive.
        try:
            import renpy
            rel = self._norm(name).lstrip("/")
            # Save files are outside packaged game assets.
            if not rel.lower().startswith("savedata/"):
                for cand in (rel, "krkr/" + rel):
                    try:
                        return renpy.loader.load(cand)
                    except Exception:
                        continue
        except Exception:
            pass
        raise last if last is not None else FileNotFoundError(name)

    def storage_loadable(self, name):
        """Return whether the file is available on disk or through the resource loader."""
        if self.plugin_storage_scheme(name):
            return self.storage_exists(name)
        for p in self._read_paths(name):
            if os.path.isfile(p):
                return True
        try:
            import renpy
            rel = self._norm(name).lstrip("/")
            if not rel.lower().startswith("savedata/"):
                for cand in (rel, "krkr/" + rel):
                    try:
                        with renpy.loader.load(cand):
                            return True
                    except Exception:
                        continue
        except Exception:
            pass
        return False

    def storage_write(self, name, data):
        if self.plugin_storage_scheme(name):
            with self.storage_output(name) as stream:
                stream.write(data.encode("utf-8") if isinstance(data, str) else data)
            return
        if self.is_zip_storage(name):
            raise PermissionError(name)
        p = self._path(name)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        if isinstance(data, str):
            data = data.encode("utf-8")
        with open(p, "wb") as f:
            f.write(data)

    @contextmanager
    def storage_output(self, name):
        medium = self.plugin_medium(name)
        if medium is not None:
            with medium.output(name) as stream:
                yield stream
            return
        if self.is_zip_storage(name):
            raise PermissionError(name)
        path = os.path.realpath(self._path(name))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with _atomic_storage_output(path) as stream:
            yield stream

    def storage_delete(self, name):
        if self.plugin_storage_scheme(name):
            raise PermissionError(name)
        try:
            os.remove(self._path(name))
        except OSError:
            pass

    def play_movie(self, name):
        self.movies_played.append(name)
        if self.movie_player is not None:
            self.movie_player(name)
            return True
        return False

    def save_slot(self, slot, data):
        self.storage_write("savedata/%s" % slot, data)

    def load_slot(self, slot):
        return self.storage_read("savedata/%s" % slot)


class MockBackend(Backend):
    """In-memory host backend that records operations for tests."""

    def __init__(self):
        self.files = {}
        self.calls = []

    def storage_exists(self, name):
        if self.is_zip_storage(name) or self.plugin_storage_scheme(name):
            return self.find_storage(name) is not None
        return to_str(name) in self.files

    def storage_read(self, name):
        if self.plugin_storage_scheme(name):
            with self.storage_open(name) as stream:
                return stream.read()
        mounted = self.mounted_zip_entry(name)
        if mounted is not None:
            return mounted[0].read(mounted[1])
        return self.files[to_str(name)]

    def storage_open(self, name):
        medium = self.plugin_medium(name)
        if medium is not None:
            return medium.open(name)
        mounted = self.mounted_zip_entry(name)
        if mounted is not None:
            return mounted[0].open(mounted[1])
        return super().storage_open(name)

    def storage_write(self, name, data):
        medium = self.plugin_medium(name)
        if medium is not None:
            with medium.output(name) as stream:
                stream.write(data.encode("utf-8") if isinstance(data, str) else data)
            return
        if self.is_zip_storage(name):
            raise PermissionError(name)
        self.files[to_str(name)] = data

    def storage_delete(self, name):
        if self.plugin_storage_scheme(name):
            raise PermissionError(name)
        self.files.pop(to_str(name), None)

    def storage_directory(self, name):
        medium = self.plugin_medium(name)
        if medium is not None:
            return medium.directory(name)
        if self.is_zip_storage(name):
            return self.zip_directory(name)
        prefix = name.replace("\\", "/").removeprefix("./").rstrip("/")
        return _storage_children(prefix + "/" if prefix else "", self.files, name)

    def play_movie(self, name):
        self.calls.append(("play_movie", to_str(name)))
        return True

    def stop_movie(self):
        self.calls.append(("stop_movie",))

    def save_slot(self, slot, data):
        self.calls.append(("save", to_str(slot)))
        self.files["save:" + to_str(slot)] = data

    def load_slot(self, slot):
        self.calls.append(("load", to_str(slot)))
        return self.files.get("save:" + to_str(slot))

    def log(self, message, *, important=False):
        super().log(message, important=important)
        self.calls.append(("log", to_str(message)))


class RenpyBackend(Backend):
    """Host services backed by the active Ren'Py runtime."""

    _DATA_PATH_DIRECTORY = "krkr-files"
    _FILE_DIRECTORY = "krkr-host-files"
    _GAME_FILE_DIRECTORY = "krkr-game-files"
    _MEDIA_PREFIX = "_rpkrkr_game_files/"
    _PLUGIN_MEDIA_PREFIX = "_rpkrkr_plugin_media/"
    _WEB_VIDEO_PREFIX = "_rpkrkr_game_video/"
    _WEB_PLUGIN_VIDEO_PREFIX = "_rpkrkr_plugin_video/"

    def __init__(self, movie_cutscene=None, save=None, load=None, log=None,
                 asset_root="", search_paths=(), *, text_encoding="auto"):
        self._movie_cutscene = movie_cutscene
        self._save = save
        self._load = load
        self._log = log
        self.asset_root = asset_root.strip("/")
        self.search_paths = tuple(search_paths)
        self.text_encoding = text_encoding
        self.auto_paths = []
        self._script_managed_archives = set()
        self._game_file_lock = RLock()
        self._save_overlay_index = SaveOverlayIndex()
        self._asset_candidate_plans = CandidatePlans()
        self._movie_play_references = {}
        self._keys_down = set()
        self._keys_pressed = set()
        self._physical_keys = {}
        self._krkr_script_cursor_visible = True
        self._krkr_menu_cursor_active = False
        self.legacy_dialog_active = False

    def _renpy(self):
        from renpy import exports
        return exports

    @cached_property
    def archive_layout(self):
        return load_archive_layout(self._renpy(), self.asset_root)

    @cached_property
    def _archive_directories(self):
        return {name: archive_directory(name) for name in self.archive_layout.archives}

    def _split_archive_storage(self, name):
        parts = archive_storage_parts(name)
        if parts is None:
            return None
        archive, member = parts
        key = self.relative_name(archive)
        member = member.replace("\\", "/").lstrip("/")
        if member:
            member = posixpath.normpath(member)
        if member == ".":
            member = ""
        if key is None or member == ".." or member.startswith("../") or any(c in member for c in ":>"):
            return None, None
        return self.archive_layout.resolve_archive(key), member

    def normalize_auto_path(self, name):
        if self.archive_layout is not None:
            archive = self._split_archive_storage(name)
            if archive is not None:
                pack, folder = archive
                if pack not in self._archive_directories:
                    return ""
                self._script_managed_archives.add(pack)
                path = normalize_archive_name(self.archive_layout.archive_path(pack))
                return path + ">" + (normalize_archive_name(folder) + "/" if folder else "")
        return super().normalize_auto_path(name)

    def get_os_name(self):
        renpy = self._renpy()
        if getattr(renpy, "android", False):
            return "Android"
        if getattr(renpy, "ios", False):
            return "iOS"
        if getattr(renpy, "emscripten", False) or getattr(renpy, "web", False):
            return "Web"
        if getattr(renpy, "mobile", False):
            return "Mobile"
        return super().get_os_name()

    def select_file(self, options):
        from .host_dialog import sdl_select_file, windows_select_file

        if not self.supports_desktop_host():
            return None
        if self.supports_windows_host():
            return windows_select_file(options, self.get_window_hwnd())
        renpy = self._renpy()
        sdl = renpy.get_sdl_dll(3)
        if sdl is not None:
            return sdl_select_file(options, sdl, renpy.get_sdl_window_pointer())

    def _legacy_dialog(self, screen, **kwargs):
        renpy = self._renpy()
        if not renpy.has_screen(screen):
            return None
        previous = self.legacy_dialog_active
        self.legacy_dialog_active = True
        try:
            result = renpy.invoke_in_new_context(renpy.call_screen, screen, _clear_layers=False,
                                                 _with_none=False, **kwargs)
        finally:
            self.legacy_dialog_active = previous
        return result if isinstance(result, str) else None

    def input_string(self, options):
        return self._legacy_dialog("krkr_legacy_input", options=options)

    def supports_portable_dialog(self):
        return self._renpy().has_screen("krkr_win32_dialog")

    def show_portable_dialog(self, dialog):
        renpy = self._renpy()
        return renpy.invoke_in_new_context(renpy.call_screen, "krkr_win32_dialog",
                                           _clear_layers=False, _with_none=False, dialog=dialog)

    def supports_portable_modeless(self):
        return self._renpy().has_screen("krkr_win32_modeless")

    def portable_dialog_changed(self):
        self._renpy().restart_interaction()

    def select_font(self, options, fonts):
        if fonts:
            return self._legacy_dialog("krkr_legacy_font_select", options=options, fonts=fonts)

    def save_pad_text(self, name, text, title, filters):
        from .host_dialog import FileDialog

        if not self.supports_desktop_host():
            return None
        initial = local_file_storage(name) or name
        chosen = self.select_file(FileDialog(initial, "", title, "tjs", filters, 1, True))
        if not chosen:
            return None
        path, _ = chosen
        if text and not text.endswith("\r\n"):
            text += "\r\n"
        encoding = "mbcs" if self.supports_windows_host() else "utf-8"
        with _atomic_storage_output(os.path.abspath(path)) as output:
            output.write(text.encode(encoding, errors="replace"))
        return path

    def legacy_window_changed(self):
        self._renpy().restart_interaction()

    @cached_property
    def _windows_menus(self):
        if self.supports_windows_host():
            from .menu_host import WindowsMenus

            return WindowsMenus()

    def menu_handle(self, command, entries):
        host = self._windows_menus
        return host.handle(command, entries) if host is not None else 0

    def refresh_menu(self, command, entries):
        host = self.__dict__.get("_windows_menus")
        if host is not None:
            host.refresh(command, entries)

    def release_menu(self, command):
        host = self.__dict__.get("_windows_menus")
        if host is not None:
            host.release(command)

    def popup_menu(self, options):
        host = self._windows_menus
        if host is not None:
            hwnd = self.get_window_hwnd()
            if hwnd:
                return host.choose(hwnd, options)
        renpy = self._renpy()
        screen = "krkr_legacy_menu_popup"
        if not renpy.has_screen(screen):
            return 0
        result = renpy.invoke_in_new_context(renpy.call_screen, screen, _clear_layers=False,
                                             _with_none=False, options=options)
        return result if isinstance(result, int) else 0

    def get_clipboard_text(self):
        return self._renpy().get_clipboard_text()

    def put_clipboard_text(self, text):
        self._renpy().put_clipboard_text(text)

    def _host_file_path(self, name):
        if self.plugin_storage_scheme(name) or not self.supports_desktop_host():
            return None
        name = to_str(name).replace("\\", "/")
        if ">" in name or (archive_storage_parts(name) is not None and self.archive_layout is not None):
            return None
        path = local_file_storage(name)
        if path is not None:
            key = self.relative_name(path)
            return path if key is None else None
        if os.path.isabs(name) and (os.name != "nt" or ntpath.splitdrive(name)[0]):
            path = os.path.normpath(name)
        return path if path is not None and self.relative_name(path) is None else None

    def host_storage_unavailable(self, name):
        name = to_str(name).replace("\\", "/")
        if self.archive_layout is not None:
            archive = archive_storage_parts(name)
            if archive is not None:
                return self.relative_name(archive[0]) is None
        return (_absolute_storage_name(name) and self.relative_name(name) is None
                and self._host_file_path(name) is None)

    def relative_name(self, name):
        """Normalize game-relative paths and paths derived from System.exePath."""
        name = to_str(name).replace("\\", "/")
        if self.plugin_storage_scheme(name) or name.startswith(self._PLUGIN_MEDIA_PREFIX):
            return None
        if name.startswith((self._MEDIA_PREFIX, self._WEB_VIDEO_PREFIX)):
            return self._media_file_key(name)
        if not name or ">" in name or (archive_storage_parts(name) is not None and self.archive_layout is not None):
            return None
        local = local_file_storage(name)
        if local is not None:
            name = local.replace("\\", "/")
        name = posixpath.normpath(name)
        comparable = os.path.normcase(name)
        savedir = self._renpy().config.savedir
        if savedir:
            savedir = posixpath.normpath(savedir.replace("\\", "/")).rstrip("/")
            if comparable == os.path.normcase(savedir):
                return "@savedir/"
            prefix = savedir + "/"
            if comparable.startswith(os.path.normcase(prefix)):
                name = name[len(prefix):]
                if ":" in name:
                    return None
                folder, _, rest = name.partition("/")
                if os.path.normcase(folder) in (self._DATA_PATH_DIRECTORY, self._FILE_DIRECTORY):
                    name = rest
                return "@savedir/" + name
        root = self.get_exe_path().replace("\\", "/").rstrip("/") + "/"
        if comparable.startswith(os.path.normcase(root)):
            name = name[len(root):]
        if name.startswith("/") or ":" in name:
            return None
        if self.asset_root and name.lower().startswith(self.asset_root.lower() + "/"):
            name = name[len(self.asset_root) + 1:]
        if name in ("", ".", "..") or name.startswith("../"):
            return None
        return name

    @classmethod
    def _media_file_key(cls, name):
        prefix = name.partition("/")[0] + "/"
        if prefix not in (cls._MEDIA_PREFIX, cls._WEB_VIDEO_PREFIX):
            return None
        revision, sep, key = name[len(prefix):].partition("/")
        if (not revision or not sep or not key or key == "." or key.startswith(("/", "../"))
                or key == ".." or ":" in key or "\\" in key or posixpath.normpath(key) != key):
            return None
        return key

    def is_game_media_path(self, name):
        return name.startswith(self._PLUGIN_MEDIA_PREFIX) or self._media_file_key(name) is not None

    def _plugin_asset_path(self, name, extensions):
        from urllib.parse import quote, unquote

        medium = self.plugin_storage_media.get(self.plugin_storage_scheme(name))
        if medium is None:
            return None
        options = (name,) if posixpath.splitext(name)[1] else (name, *(name + ext for ext in extensions))
        for candidate in options:
            if medium.exists(candidate):
                with medium.open(candidate) as stream:
                    digest = sha256()
                    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                        digest.update(chunk)
                break
        else:
            return None

        config = self._renpy().config
        previous_open = getattr(config, "file_open_callback", None)
        previous_loadable = getattr(config, "loadable_callback", None)
        if getattr(previous_open, "_rpkrkr_plugin_storage", None) is not self:
            video_urls = getattr(previous_open, "_rpkrkr_video_urls", {})

            def storage_name(path):
                return unquote(path.partition("/")[2].partition("/")[2])

            def open_media(path):
                if path.startswith(self._WEB_PLUGIN_VIDEO_PREFIX):
                    if path not in video_urls:
                        name = storage_name(path)
                        try:
                            with self.storage_open(name) as stream:
                                video_urls[path] = self._web_video_stream_url(stream, name, path)
                        except FileNotFoundError:
                            return None
                    return "url:" + video_urls[path]
                if path.startswith(self._PLUGIN_MEDIA_PREFIX):
                    try:
                        return self.storage_open(storage_name(path))
                    except OSError:
                        return None
                return previous_open(path) if previous_open is not None else None

            def loadable_media(path):
                if path.startswith((self._PLUGIN_MEDIA_PREFIX, self._WEB_PLUGIN_VIDEO_PREFIX)):
                    return self.storage_exists(storage_name(path))
                return bool(previous_loadable and previous_loadable(path))

            # A game-file reader may wrap this callback after the first lookup.
            open_media._rpkrkr_plugin_storage = self
            open_media._rpkrkr_plain_asset_passthrough = (
                previous_open is None or getattr(previous_open, "_rpkrkr_plain_asset_passthrough", False))
            loadable_media._rpkrkr_plain_asset_passthrough = (
                previous_loadable is None or getattr(previous_loadable, "_rpkrkr_plain_asset_passthrough", False))
            open_media._rpkrkr_game_file_reader = getattr(previous_open, "_rpkrkr_game_file_reader", False)
            open_media._rpkrkr_video_urls = video_urls
            config.file_open_callback = open_media
            register_plain_asset_callback(loadable_media, previous_loadable)
            config.loadable_callback = loadable_media

        return self._PLUGIN_MEDIA_PREFIX + digest.hexdigest()[:24] + "/" + quote(candidate, safe="")

    @classmethod
    def _install_media_reader(cls, config):
        """Give Ren'Py an open stream for files in its game-data directory."""
        previous_open = getattr(config, "file_open_callback", None)
        if getattr(previous_open, "_rpkrkr_game_file_reader", False) is True:
            return
        previous_loadable = getattr(config, "loadable_callback", None)
        prefixes = cls._MEDIA_PREFIX, cls._WEB_VIDEO_PREFIX
        video_urls = getattr(previous_open, "_rpkrkr_video_urls", {})

        def media_file(name):
            key = cls._media_file_key(name)
            if key is None or not config.savedir:
                return None
            return cls._find_game_file_in_save_locations(config, key)

        def open_media(name):
            if not name.startswith(prefixes):
                return previous_open(name) if previous_open is not None else None
            path = media_file(name)
            if path is not None and os.path.isfile(path):
                if name.startswith(cls._WEB_VIDEO_PREFIX):
                    if name not in video_urls:
                        import emscripten
                        from json import dumps
                        from mimetypes import guess_type

                        # Ren'Py's browser video channel consumes URLs. Build
                        # the Blob without a whole-file JS typed array.
                        media_type = guess_type(name)[0] or "application/octet-stream"
                        url = emscripten.run_script_string(f"""
                            (() => {{
                                try {{
                                    const file = FS.open({dumps(path)}, "r");
                                    const parts = [];
                                    try {{
                                        const chunk = new Uint8Array(1024 * 1024);
                                        let count;
                                        while ((count = FS.read(file, chunk, 0, chunk.length)) > 0) {{
                                            parts.push(new Blob([chunk.subarray(0, count)]));
                                        }}
                                    }} finally {{
                                        FS.close(file);
                                    }}
                                    return URL.createObjectURL(new Blob(parts, {{type: {dumps(media_type)}}}));
                                }} catch (error) {{
                                    return "error:" + String(error);
                                }}
                            }})()
                        """)
                        if url.startswith("error:"):
                            raise OSError(url.removeprefix("error:"))
                        video_urls[name] = url
                    return "url:" + video_urls[name]
                try:
                    # Web audio can pass IOPath to JS without serializing bytes.
                    return open_file(path, "rb")
                except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
                    pass
            return None

        def loadable_media(name):
            if name.startswith(prefixes):
                path = media_file(name)
                return path is not None and os.path.isfile(path)
            return bool(previous_loadable and previous_loadable(name))

        try:
            from renpy.pygame.iostream import IOPath as open_file
        except ImportError:
            def open_file(path, mode):
                return open(path, mode, buffering=0)

        open_media._rpkrkr_game_file_reader = True
        open_media._rpkrkr_plain_asset_passthrough = (
            previous_open is None or getattr(previous_open, "_rpkrkr_plain_asset_passthrough", False))
        loadable_media._rpkrkr_plain_asset_passthrough = (
            previous_loadable is None or getattr(previous_loadable, "_rpkrkr_plain_asset_passthrough", False))
        open_media._rpkrkr_video_urls = video_urls
        open_media._rpkrkr_plugin_storage = getattr(previous_open, "_rpkrkr_plugin_storage", None)
        config.file_open_callback = open_media
        register_plain_asset_callback(loadable_media, previous_loadable)
        config.loadable_callback = loadable_media

    @staticmethod
    def _web_video_stream_url(stream, name, path):
        import emscripten
        from base64 import b64encode
        from json import dumps
        from mimetypes import guess_type

        media_type = guess_type(name)[0] or "application/octet-stream"
        key = dumps(path)
        parts = f"globalThis.rpkrkrPluginVideoParts.get({key})"
        emscripten.run_script(f"(globalThis.rpkrkrPluginVideoParts ??= new Map()).set({key}, [])")
        try:
            # The Web Python build has no ctypes. Transfer bounded chunks across
            # the bridge, keeping each immutable part only in the browser.
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                encoded = b64encode(chunk).decode("ascii")
                emscripten.run_script(f"""
                    (() => {{
                        const data = atob({dumps(encoded)});
                        const bytes = new Uint8Array(data.length);
                        for (let i = 0; i < data.length; ++i) {{
                            bytes[i] = data.charCodeAt(i);
                        }}
                        {parts}.push(new Blob([bytes]));
                    }})()
                """)
            return emscripten.run_script_string(
                f"URL.createObjectURL(new Blob({parts}, {{type: {dumps(media_type)}}}))"
            )
        finally:
            emscripten.run_script(f"globalThis.rpkrkrPluginVideoParts.delete({key})")

    def movie_play_path(self, path):
        if not getattr(self._renpy(), "emscripten", False):
            return path
        if path.startswith(self._MEDIA_PREFIX):
            play = self._WEB_VIDEO_PREFIX + path[len(self._MEDIA_PREFIX):]
        elif path.startswith(self._PLUGIN_MEDIA_PREFIX):
            play = self._WEB_PLUGIN_VIDEO_PREFIX + path[len(self._PLUGIN_MEDIA_PREFIX):]
        else:
            return path
        self._movie_play_references[play] = self._movie_play_references.get(play, 0) + 1
        return play

    def release_movie_play_path(self, path):
        if not path or not path.startswith((self._WEB_VIDEO_PREFIX, self._WEB_PLUGIN_VIDEO_PREFIX)):
            return
        references = self._movie_play_references.get(path, 0)
        if references > 1:
            self._movie_play_references[path] = references - 1
            return
        self._movie_play_references.pop(path, None)
        callback = self._renpy().config.file_open_callback
        url = getattr(callback, "_rpkrkr_video_urls", {}).pop(path, None)
        if url:
            import emscripten
            from json import dumps

            emscripten.run_script(f"URL.revokeObjectURL({dumps(url)})")

    def _game_media_path(self, config, key, directories, directory_exists, possible_file=None):
        path = self._find_game_file_in_directories(
            directories, key, directory_exists=directory_exists, possible_file=possible_file)
        if path is None:
            return None
        try:
            info = os.stat(path)
        except (FileNotFoundError, NotADirectoryError):
            return None
        if not stat.S_ISREG(info.st_mode):
            return None
        self._install_media_reader(config)
        key = key.removeprefix("@savedir/")
        revision = f"{info.st_mtime_ns:x}-{info.st_ino:x}-{info.st_size:x}"
        return self._MEDIA_PREFIX + revision + "/" + key

    @staticmethod
    def _refresh_image_loadability(renpy, path):
        from unicodedata import normalize

        loader = renpy.loader
        paths = [prefix + path for prefix in loader.get_prefixes()]
        for candidate in (*[loader.get_translate_path(path) for path in paths], *paths):
            if candidate is not None:
                canonical = loader.lower_map.get(normalize("NFC", candidate.lower()), candidate)
                loader.loadable_cache.pop(canonical, None)

    def _flat_asset_candidates(self, name, extensions):
        filenames = [name]
        if extensions and not posixpath.splitext(name)[1]:
            filenames.extend(name + ext for ext in extensions)
        locations = ("",) if name.startswith("@savedir/") else ("", *reversed(self.auto_paths), *self.search_paths)
        for filename in filenames:
            for path in locations:
                if self.plugin_storage_scheme(path):
                    yield path.rstrip("/") + "/" + filename, None
                else:
                    candidate = self.relative_name(path.rstrip("/") + "/" + filename) if path else filename
                    yield candidate, candidate

    def _is_placed_asset_name(self, name):
        name = to_str(name).replace("\\", "/")
        if self.asset_root:
            return name.lower().startswith(self.asset_root.lower() + "/")
        directory, separator, _ = name.partition("/")
        return bool(separator and _resource_index_key(directory) in self._archive_roots)

    @cached_property
    def _archive_roots(self):
        return {_resource_index_key(directory): archive for archive, directory in self._archive_directories.items()}

    def _loose_asset_key(self, key):
        top = _resource_index_key(key.partition("/")[0])
        if top != ARCHIVE_LAYOUT_FILENAME and top not in self._archive_roots:
            return key

    def _archive_asset_locations(self, name):
        """Yield loader paths and save overlay keys in storage lookup order."""
        archive = self._split_archive_storage(name)
        if archive is not None:
            pack, member = archive
            if pack in self._archive_directories and member:
                yield self._archive_directories[pack] + "/" + member, None
            return

        relative = self.relative_name(name)
        if relative is None:
            return
        # Names sent back from the Ren'Py loader and absolute names under
        # System.exePath are already placed in the loose resource tree.
        if self._is_placed_asset_name(name):
            yield relative, None
            return
        if relative.startswith("@savedir/") or _absolute_storage_name(name):
            yield self._loose_asset_key(relative), relative
            return

        primary = self.archive_layout.primary
        basename = posixpath.basename(relative)
        yield None, relative
        if primary is not None:
            yield self._archive_directories[primary] + "/" + relative, None
        loose = self._loose_asset_key(relative)
        if loose:
            yield loose, None

        for path in reversed(self.auto_paths):
            archive = self._split_archive_storage(path)
            if archive is not None:
                pack, folder = archive
                if pack in self._archive_directories:
                    prefix = self._archive_directories[pack] + "/"
                    if folder:
                        prefix += folder + "/"
                    yield prefix + basename, None
            elif self.plugin_storage_scheme(path):
                yield path.rstrip("/") + "/" + basename, None
            else:
                candidate = self.relative_name(path.rstrip("/") + "/" + basename)
                if candidate is not None:
                    yield None, candidate
                    if primary is not None and not _absolute_storage_name(path):
                        yield self._archive_directories[primary] + "/" + candidate, None
                    loose = self._loose_asset_key(candidate)
                    if loose:
                        yield loose, None

        # Keep the legacy patches visible when the game does not mount them
        # itself. A script can move a patch into the ordered auto-path list.
        for pack in reversed(self.archive_layout.patches):
            if pack not in self._script_managed_archives:
                prefix = self._archive_directories[pack] + "/"
                yield prefix + relative, None
                for path in self.search_paths:
                    if path and not self.plugin_storage_scheme(path):
                        yield prefix + path.rstrip("/") + "/" + basename, None

        for path in self.search_paths:
            if not path:
                continue
            if self.plugin_storage_scheme(path):
                yield path.rstrip("/") + "/" + basename, None
                continue
            candidate = self.relative_name(path.rstrip("/") + "/" + basename)
            if candidate is not None:
                yield None, candidate
                if primary is not None:
                    yield self._archive_directories[primary] + "/" + candidate, None
                loose = self._loose_asset_key(candidate)
                if loose:
                    yield loose, None

    def _archive_asset_candidates(self, name, extensions):
        archive = archive_storage_parts(name)
        filename = archive[1] if archive is not None else name
        if not filename:
            return
        extension = posixpath.splitext(filename)[1].lower()
        if not extension:
            for suffix in ("", *extensions):
                yield from self._archive_asset_locations(name + suffix)
            return

        suffix = extension[1:]
        video = suffix != "webm" and suffix in VIDEO_UNSUPPORTED_EXTS
        if not video and suffix not in TLG_EXTS:
            yield from self._archive_asset_locations(name)
            return

        for asset, overlay in self._archive_asset_locations(name):
            candidate = asset or overlay
            if self.plugin_storage_scheme(candidate):
                yield asset, overlay
                continue
            png = png_storage_name(candidate, tlg_only=True)
            stem = posixpath.splitext(candidate)[0]
            variants = []
            if png != candidate:
                variants.append(png)
            if video and ".webm" in extensions:
                variants.append(stem + ".webm")
            variants.append(candidate)
            if video and ".webm" not in extensions:
                variants.append(stem + ".webm")
            for variant in variants:
                yield variant if asset else None, variant if overlay else None

    def asset_path(self, name, extensions=(), *, include_game_files=False, live_image=False):
        if self.plugin_storage_scheme(name):
            return self._plugin_asset_path(name, extensions)
        renpy = self._renpy()
        name = to_str(name).replace("\\", "/")
        if name.startswith(self._PLUGIN_MEDIA_PREFIX):
            return name if renpy.loadable(name) else None
        asset_root = self.asset_root + "/" if self.asset_root else ""
        if self.archive_layout is None:
            name = self.relative_name(name)
            if name is None or (name.startswith("@savedir/") and not include_game_files):
                return None
            generate = self._flat_asset_candidates
        else:
            generate = self._archive_asset_candidates
        if live_image and self.supports_desktop_host():
            from .image_source import _stock_loader

            live_image = _stock_loader(renpy)
        else:
            live_image = False
        config = renpy.config
        save_directories = {}
        save_root = getattr(config, "savedir", None)
        overlay_directories = {}
        overlay_hints = {}
        path_lookup = None
        exact_path_lookup = None
        exact_probe = getattr(getattr(renpy, "loader", None), "_exact_loose_file_probe", None)
        has_index_hook = callable(getattr(getattr(renpy, "loader", None), "_can_index_loose_files", None))
        # Browser storage can be changed by its sync callbacks. Use direct
        # probing there, in the SDK's Web simulator, and on unmodified SDKs.
        index_files = has_index_hook and not (getattr(renpy, "emscripten", False) or getattr(renpy, "web", False))
        plan_candidates = (index_files and can_index_loose_files(renpy, asset_root + name)
                           and not name.startswith("_rpkrkr_")
                           and not any(self.plugin_storage_scheme(path) for path in self.auto_paths)
                           and not any(self.plugin_storage_scheme(path) for path in self.search_paths))
        if plan_candidates and type(extensions) in (tuple, list) and all(type(ext) is str for ext in extensions):
            context = (self.asset_root, self.archive_layout, config.gamedir, config.savedir,
                       tuple(self.auto_paths), tuple(self.search_paths), frozenset(self._script_managed_archives))
            candidates = self._asset_candidate_plans.candidates(context, name, tuple(extensions), generate)
        else:
            candidates = generate(name, extensions)
        # A primary archive, auto path and fallback search path can yield the
        # same loader name. Only reuse ordinary misses within this lookup.
        missed_assets = set() if plan_candidates and not live_image else None

        def loose_roots():
            basedir = getattr(config, "basedir", None)
            return tuple(os.path.join(basedir, directory) for directory in getattr(config, "searchpath", ())
                         if isinstance(directory, str)) if isinstance(basedir, str) else ()

        def indexed_paths():
            nonlocal path_lookup
            if path_lookup is None:
                path_lookup = self._save_overlay_index.lookup(loose_roots=loose_roots())
            return path_lookup

        def indexed_loose_paths():
            nonlocal exact_path_lookup
            if not callable(exact_probe):
                return indexed_paths()
            if exact_path_lookup is None:
                exact_path_lookup = exact_probe(self._save_overlay_index.loose_file_probe(loose_roots()))
            return exact_path_lookup

        def directory_exists(savedir, folder):
            key = savedir, folder
            if key not in overlay_directories:
                try:
                    overlay_directories[key] = stat.S_ISDIR(os.stat(os.path.join(savedir, folder)).st_mode)
                except (FileNotFoundError, NotADirectoryError):
                    overlay_directories[key] = False
                except OSError:
                    # Directory attributes may be restricted while individual files are readable.
                    overlay_directories[key] = True
            return overlay_directories[key]

        for candidate, overlay in candidates:
            if self.plugin_storage_scheme(candidate):
                asset = self._plugin_asset_path(candidate, ())
                if asset is not None:
                    return asset
                save_directories.clear()
                overlay_directories.clear()
                overlay_hints.clear()
                path_lookup = None
                exact_path_lookup = None
                if missed_assets is not None:
                    missed_assets.clear()
                continue
            if overlay and include_game_files:
                # Reuse probes unless a loadability callback can change the overlay.
                custom = getattr(config, "loadable_callback", None)
                reuse = custom is None or getattr(custom, "_rpkrkr_plain_asset_passthrough", False) is True
                explicit = overlay.startswith("@savedir/")
                if not reuse:
                    save_directories.clear()
                    overlay_directories.clear()
                    overlay_hints.clear()
                    path_lookup = None
                    exact_path_lookup = None
                if explicit not in save_directories:
                    save_directories[explicit] = self._game_storage_directories(config, overlay)
                directories = save_directories[explicit]
                may_contain = None
                if reuse and plan_candidates:
                    if explicit not in overlay_hints:
                        overlay_hints[explicit] = self._save_overlay_index.overlay_top_level(
                            directories, self._GAME_FILE_DIRECTORY, self._FILE_DIRECTORY)
                    may_contain = overlay_hints[explicit]
                if may_contain is None or may_contain(overlay):
                    possible_file = indexed_paths() if reuse and index_files else None
                    logical = self._game_media_path(config, overlay, directories,
                                                     directory_exists if reuse else None, possible_file)
                    if logical is not None:
                        return logical
            if candidate and not candidate.startswith("@savedir/"):
                asset = asset_root + candidate
                stock = can_index_loose_files(renpy, asset)
                if stock and missed_assets is not None and asset in missed_assets:
                    continue
                possible_file = indexed_loose_paths() if index_files and stock else None
                if asset_loadable(renpy, asset, possible_loose_file=possible_file):
                    return asset
                if live_image:
                    self._refresh_image_loadability(renpy, asset)
                    if asset_loadable(renpy, asset, possible_loose_file=possible_file):
                        return asset
                if stock and missed_assets is not None:
                    missed_assets.add(asset)
                if not stock:
                    # A custom loader can write into the filesystem before
                    # the next candidate even when it returns False.
                    path_lookup = None
                    exact_path_lookup = None
                    current_save_root = getattr(config, "savedir", None)
                    if has_index_hook or current_save_root != save_root:
                        save_directories.clear()
                    save_root = current_save_root
                    overlay_directories.clear()
                    overlay_hints.clear()
                    if missed_assets is not None:
                        missed_assets.clear()
        return None

    def _find_storage(self, name):
        path = self._host_file_path(name)
        if path is not None:
            return name if os.path.isfile(path) else None
        key = self.relative_name(name)
        if self.archive_layout is not None and self.archive_layout.resolve_archive(key) is not None:
            return name
        if ((self.archive_layout is None or not self._is_placed_asset_name(name))
                and self._find_game_file_in_save_locations(self._renpy().config, key) is not None):
            return name
        return self.asset_path(name, include_game_files=True)

    def find_storage(self, name):
        if (self.archive_layout is not None and not self.is_zip_storage(name)
                and not self.plugin_storage_scheme(name)):
            return self._find_storage(name)
        return super().find_storage(name)

    def placed_storage(self, name):
        placed = self.find_storage(name)
        if placed is None or self.archive_layout is None:
            return placed
        root = self.asset_root + "/" if self.asset_root else ""
        if not placed.startswith(root):
            return placed
        directory, separator, member = placed.removeprefix(root).partition("/")
        pack = self._archive_roots.get(_resource_index_key(directory))
        if separator and pack is not None:
            return normalize_archive_name(self.archive_layout.archive_path(pack)) + ">" + member
        return placed

    def storage_exists(self, name):
        return self.find_storage(name) is not None

    def storage_directory(self, name):
        medium = self.plugin_medium(name)
        if medium is not None:
            return medium.directory(name)
        if self.is_zip_storage(name):
            return self.zip_directory(name)
        path = self._host_file_path(name)
        if path is not None:
            with os.scandir(path) as children:
                return [child.name + ("/" if child.is_dir() else "") for child in children]
        renpy = self._renpy()
        root = self.asset_root + "/" if self.asset_root else ""
        layout = self.archive_layout
        if layout is not None:
            archive = self._split_archive_storage(name)
            if archive is not None:
                pack, directory = archive
                if pack not in self._archive_directories:
                    raise FileNotFoundError(name)
                if not directory:
                    prefix = root + self._archive_directories[pack] + "/"
                    return _storage_children("", (p[len(prefix):] for p in renpy.list_files()
                                                  if p.startswith(prefix)), name)
                prefix = root + self._archive_directories[pack] + "/" + normalize_archive_name(directory) + "/"
                return _storage_children(prefix, renpy.list_files(), name)
        key = self.relative_name(name)
        if key is None:
            candidate = name.replace("\\", "/").rstrip("/")
            if candidate not in ("", ".", self.asset_root, self.get_exe_path().replace("\\", "/").rstrip("/")):
                raise FileNotFoundError(name)
            key = ""
        prefix = key.rstrip("/") + "/" if key else ""
        files = [] if key.startswith("@savedir/") else [
            path[len(root):] for path in renpy.list_files() if path.startswith(root)
        ]
        logical = layout is not None and not key.startswith("@savedir/") and not self._is_placed_asset_name(name)
        if logical:
            loose = [path for path in files if self._loose_asset_key(path) is not None]
            alias_prefix = normalize_archive_name(prefix)
            for pack in layout.archives:
                path = normalize_archive_name(layout.archive_path(pack))
                if path.startswith(alias_prefix):
                    loose.append(prefix + path[len(alias_prefix):])
            if layout.primary is not None and not _absolute_storage_name(name.replace("\\", "/")):
                prefix_in_files = self._archive_directories[layout.primary] + "/"
                loose = [path[len(prefix_in_files):] for path in files if path.startswith(prefix_in_files)] + loose
            files = loose
        user_directory = False
        game_directory = False
        for savedir in self._game_storage_directories(renpy.config, key):
            user_path = os.path.join(savedir, self._FILE_DIRECTORY, key.removeprefix("@savedir/"))
            if os.path.isdir(user_path) and self._within_game_directory(savedir, user_path):
                user_directory = True
                with os.scandir(user_path) as children:
                    files.extend(prefix + child.name + ("/" if child.is_dir() else "") for child in children)
            game_path = self._game_path(savedir, key, directory=True)
            if game_path and os.path.isdir(game_path) and self._within_game_directory(
                    savedir, game_path, self._GAME_FILE_DIRECTORY):
                game_directory = True
                with os.scandir(game_path) as children:
                    for child in children:
                        if child.name.endswith(".dir") and child.is_dir():
                            files.append(prefix + child.name[:-4] + "/")
                        elif child.name.endswith(".save") and child.is_file():
                            files.append(prefix + child.name[:-5])
        try:
            return _storage_children(prefix, files, name)
        except FileNotFoundError:
            if user_directory or game_directory:
                return []
            if logical and self._loose_asset_key(key) is None:
                raise
            local = self.storage_local_path(name)
            if local is None:
                raise
            with os.scandir(local) as children:
                return [child.name + ("/" if child.is_dir() else "") for child in children]

    def _user_file_root(self):
        savedir = self._renpy().config.savedir
        return os.path.join(savedir, self._FILE_DIRECTORY) if savedir else None

    def _user_file_path(self, key):
        root = self._user_file_root()
        if root is not None and key is not None:
            return os.path.join(root, key.removeprefix("@savedir/"))
        return None

    @classmethod
    def _within_game_directory(cls, savedir, path, folder=None):
        root = os.path.normcase(os.path.join(os.path.realpath(savedir), folder or cls._FILE_DIRECTORY))
        resolved = os.path.normcase(os.path.realpath(path))
        return resolved == root or resolved.startswith(root + os.sep)

    @classmethod
    def _game_storage_directories(cls, config, key=None):
        savedir = config.savedir
        if key and key.startswith("@savedir/"):
            return [savedir] if savedir else []

        renpy_module = sys.modules.get("renpy")
        loadsave = getattr(renpy_module, "loadsave", None) if renpy_module else None
        if loadsave is None:
            loadsave = sys.modules.get("renpy.loadsave")
        location = getattr(loadsave, "location", None) if loadsave else None
        active_locations = getattr(location, "active_locations", None)
        if active_locations is None:
            return [savedir] if savedir else []

        directories = []
        seen = set()
        for save_location in active_locations():
            directory = getattr(save_location, "directory", None)
            if not directory:
                continue
            normalized = os.path.normcase(os.path.abspath(directory))
            if normalized not in seen:
                seen.add(normalized)
                directories.append(directory)

        return directories or ([savedir] if savedir else [])

    @classmethod
    def _game_path(cls, savedir, key, *, directory=False):
        if not savedir or key is None:
            return None
        logical = key.removeprefix("@savedir/").rstrip("/")
        parts = logical.split("/") if logical else []
        if any(part in ("", ".", "..") for part in parts) or (not parts and not directory):
            return None
        physical = [part + ".dir" for part in parts]
        if not directory:
            physical[-1] = parts[-1] + ".save"
        return os.path.join(savedir, cls._GAME_FILE_DIRECTORY, *physical)

    @classmethod
    def _find_game_file(cls, savedir, key, *, include_host=True):
        path = cls._game_path(savedir, key)
        if path and os.path.isfile(path) and cls._within_game_directory(savedir, path, cls._GAME_FILE_DIRECTORY):
            return path
        if include_host and path:
            physical = os.path.join(savedir, cls._FILE_DIRECTORY, key.removeprefix("@savedir/"))
            if os.path.isfile(physical) and cls._within_game_directory(savedir, physical):
                return physical
        return None

    @classmethod
    def _find_game_file_in_save_locations(cls, config, key, *, include_host=True):
        directories = cls._game_storage_directories(config, key)
        return cls._find_game_file_in_directories(directories, key, include_host=include_host)

    @classmethod
    def _find_game_file_in_directories(cls, directories, key, *, include_host=True,
                                       directory_exists=None, possible_file=None):
        game_paths = []
        host_paths = []
        for savedir in directories:
            check_game = directory_exists is None or directory_exists(savedir, cls._GAME_FILE_DIRECTORY)
            check_host = include_host and (directory_exists is None or directory_exists(savedir, cls._FILE_DIRECTORY))
            if not (check_game or check_host):
                continue
            game_path = cls._game_path(savedir, key)
            if (check_game and game_path and (possible_file is None or possible_file(game_path))
                    and os.path.isfile(game_path)
                    and cls._within_game_directory(savedir, game_path, cls._GAME_FILE_DIRECTORY)):
                game_paths.append(game_path)

            if check_host and game_path:
                host_path = os.path.join(savedir, cls._FILE_DIRECTORY, key.removeprefix("@savedir/"))
                if ((possible_file is None or possible_file(host_path)) and os.path.isfile(host_path)
                        and cls._within_game_directory(savedir, host_path)):
                    host_paths.append(host_path)

        newest_path = None
        newest_mtime = -1
        for path in game_paths or host_paths:
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                continue
            if mtime > newest_mtime:
                newest_path = path
                newest_mtime = mtime
        return newest_path

    def storage_has_game_file(self, name):
        return self._find_game_file_in_save_locations(
            self._renpy().config, self.relative_name(name), include_host=False) is not None

    def _game_output_paths(self, name):
        config = self._renpy().config
        key = self.relative_name(name)
        paths = []
        for savedir in self._game_storage_directories(config, key):
            path = self._game_path(savedir, key)
            if path is None or not self._within_game_directory(savedir, path, self._GAME_FILE_DIRECTORY):
                raise PermissionError(name)
            paths.append(path)
        if not paths:
            raise OSError("Ren'Py save directory is unavailable")
        return paths

    def _game_output_path(self, name):
        return self._game_output_paths(name)[0]

    def storage_move_game_file(self, source, destination, *, replace=False):
        with self._game_file_lock:
            source_key = self.relative_name(source)
            destination_key = self.relative_name(destination)
            source_path = self._find_game_file_in_save_locations(
                self._renpy().config, source_key, include_host=False)
            if source_path is None:
                return False
            if replace and destination_key is not None:
                for path in self._game_output_paths(destination):
                    try:
                        if os.path.samefile(source_path, path):
                            return True
                    except FileNotFoundError:
                        pass
            if not replace and self.storage_exists(destination):
                return False
            source_stat = os.stat(source_path)
            with open(source_path, "rb") as input_stream, self.storage_output(destination) as output_stream:
                copyfileobj(input_stream, output_stream, 1024 * 1024)
            host_path = self._host_file_path(destination)
            destination_paths = ([self._writable_host_path(host_path)] if host_path else
                                 self._game_output_paths(destination))
            for path in destination_paths:
                if path is not None:
                    os.utime(path, ns=(source_stat.st_atime_ns, source_stat.st_mtime_ns))
            self.storage_delete(source)
            self._sync_game_files()
            return True

    def _game_file_for_write(self, name):
        key = self.relative_name(name)
        if not key or key == "@savedir/":
            raise ValueError("Invalid game storage name: %s" % name)
        path = self._user_file_path(key)
        if path is None:
            raise OSError("Ren'Py save directory is unavailable")

        if not self._within_game_directory(self._renpy().config.savedir, path):
            raise PermissionError(name)
        return path

    def _sync_game_files(self):
        if getattr(self._renpy(), "emscripten", False):
            from renpy.savelocation import syncfs

            syncfs()

    def _writable_host_path(self, path):
        if self.get_os_name() == "macOS":
            resolved = os.path.realpath(path)
            if any(part.lower().endswith(".app") for part in resolved.split(os.sep)):
                return None
        return path

    def storage_local_path(self, name, *, writable=False):
        path = self._host_file_path(name)
        if path is not None:
            return self._writable_host_path(path) if writable else path
        if not self.supports_desktop_host():
            return None
        key = self.relative_name(name)
        if key is None:
            return None
        if key.startswith("@savedir/"):
            generated = self._find_game_file_in_save_locations(
                self._renpy().config, key, include_host=False)
            if generated is not None:
                return self._writable_host_path(generated) if writable else generated
            user_path = self._user_file_path(key)
            return self._writable_host_path(user_path) if writable and user_path else user_path
        generated = self._find_game_file_in_save_locations(self._renpy().config, key, include_host=False)
        if generated is not None:
            return self._writable_host_path(generated) if writable else generated
        user_path = self._user_file_path(key)
        if writable and self.get_os_name() in ("macOS", "Linux"):
            if user_path is None or self._writable_host_path(user_path) is None:
                return None
            return os.path.normpath(user_path)
        if user_path is not None and os.path.lexists(user_path):
            return os.path.normpath(user_path)
        return os.path.join(self.get_exe_path(), key)

    def prepare_local_destination(self, name, path):
        key = self.relative_name(name)
        if key is None or key.startswith("@savedir/") or self.get_os_name() not in ("macOS", "Linux"):
            return
        user_path = self._user_file_path(key)
        if user_path is None or os.path.normpath(path) != os.path.normpath(user_path):
            return
        resource_parent = os.path.join(self.get_exe_path(), os.path.dirname(key))
        if os.path.isdir(resource_parent):
            os.makedirs(os.path.dirname(path), exist_ok=True)
        else:
            os.makedirs(self._user_file_path(""), exist_ok=True)

    def storage_read(self, name):
        with self.storage_open(name) as stream:
            return stream.read()

    def storage_open(self, name):
        medium = self.plugin_medium(name)
        if medium is not None:
            return medium.open(name)
        if isinstance(name, str) and name.startswith(self._PLUGIN_MEDIA_PREFIX):
            return self._renpy().open_file(name, encoding=False)
        mounted = self.mounted_zip_entry(name)
        if mounted is not None:
            return mounted[0].open(mounted[1])
        path = self._host_file_path(name)
        if path is not None:
            return open(path, "rb")
        if self.archive_layout is None or not self._is_placed_asset_name(name):
            key = self.relative_name(name)
            path = self._find_game_file_in_save_locations(self._renpy().config, key)
            if path is not None:
                return open(path, "rb")
        asset = self.asset_path(name, include_game_files=True)
        if asset is None:
            raise FileNotFoundError(name)
        return self._renpy().open_file(asset, encoding=False)

    def storage_write(self, name, data):
        if self.is_zip_storage(name):
            raise PermissionError(name)
        if isinstance(data, str):
            data = data.encode("utf-8")
        path = self._host_file_path(name)
        if path is not None:
            path = self._writable_host_path(path)
            if path is None:
                raise PermissionError(name)
            try:
                with open(path, "wb") as stream:
                    stream.write(data)
            finally:
                self._save_overlay_index.clear()
            return
        with self.storage_output(name) as stream:
            stream.write(data)

    @contextmanager
    def storage_output(self, name):
        medium = self.plugin_medium(name)
        if medium is not None:
            with medium.output(name) as stream:
                yield stream
            return
        if self.is_zip_storage(name):
            raise PermissionError(name)
        host_path = self._host_file_path(name)
        if host_path is not None:
            path = self._writable_host_path(os.path.realpath(host_path))
            if path is None:
                raise PermissionError(name)
            try:
                with _atomic_storage_output(path) as stream:
                    yield stream
            finally:
                self._save_overlay_index.clear()
            return
        paths = self._game_output_paths(name)
        path = paths[0]
        with self._game_file_lock:
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with _atomic_storage_output(path) as stream:
                    yield stream
                for mirror_path in paths[1:]:
                    os.makedirs(os.path.dirname(mirror_path), exist_ok=True)
                    with open(path, "rb") as source:
                        with _atomic_storage_output(mirror_path) as mirror:
                            copyfileobj(source, mirror, 1024 * 1024)
                self._sync_game_files()
            finally:
                self._save_overlay_index.clear()

    @contextmanager
    def storage_update(self, name, offset):
        if self.plugin_storage_scheme(name):
            with super().storage_update(name, offset) as stream:
                yield stream
            return
        with self._game_file_lock:
            if (self._host_file_path(name) is None
                    and self._find_game_file_in_save_locations(
                        self._renpy().config, self.relative_name(name)) is None):
                raise FileNotFoundError(name)
            with super().storage_update(name, offset) as stream:
                yield stream

    def storage_delete(self, name):
        if self.is_zip_storage(name) or self.plugin_storage_scheme(name):
            raise PermissionError(name)
        path = self._host_file_path(name)
        if path is not None:
            path = self._writable_host_path(path)
            if path is None:
                raise PermissionError(name)
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
            else:
                self._save_overlay_index.clear()
            return
        key = self.relative_name(name)
        if not key or key == "@savedir/" or self._user_file_path(key) is None:
            return
        with self._game_file_lock:
            deleted = False
            try:
                for savedir in self._game_storage_directories(self._renpy().config, key):
                    targets = (
                        (self._GAME_FILE_DIRECTORY, self._game_path(savedir, key)),
                        (self._FILE_DIRECTORY, os.path.join(savedir, self._FILE_DIRECTORY, key.removeprefix("@savedir/"))),
                    )
                    for folder, target in targets:
                        if target and self._within_game_directory(savedir, target, folder):
                            with suppress(FileNotFoundError):
                                os.unlink(target)
                                deleted = True
            finally:
                if deleted:
                    self._save_overlay_index.clear()
            if deleted:
                self._sync_game_files()

    def play_movie(self, name):
        name = to_str(name)
        renpy = self._renpy()
        name = self.asset_path(name, include_game_files=True) or name
        if not renpy.loadable(name):
            self.log("视频不存在，跳过: %s" % name)
            return True

        play = self.movie_play_path(name)
        try:
            if self._movie_cutscene is not None:
                self._movie_cutscene(play)
            else:
                renpy.movie_cutscene(play)
            return True
        except Exception as e:
            self.log("视频播放失败（已跳过）: %s: %r" % (name, e))
            return True
        finally:
            self.release_movie_play_path(play)

    def save_slot(self, slot, data):
        if self._save is not None:
            self._save(to_str(slot))
            return
        self._renpy().save(to_str(slot))

    def load_slot(self, slot):
        if self._load is not None:
            return self._load(to_str(slot))
        self._renpy().load(to_str(slot))
        return None

    def log(self, message, *, important=False):
        super().log(message, important=important)
        if self._log is not None:
            self._log(message)
            return
        try:
            self._renpy().log(to_str(message))
        except Exception:
            print("[KRKR] " + to_str(message))

    def write_debug_log(self, path, text, *, clear=False):
        key = self.relative_name(path)
        if key and key != "@savedir/" and self._user_file_path(key) is not None:
            _write_debug_log_file(self._game_file_for_write(path), text, clear)
            self._sync_game_files()

    def write_diagnostic_dump(self, name, data):
        path = os.path.join(self.get_data_path(), name)
        local = self.storage_local_path(path, writable=True) if self.get_personal_path() else None
        if local is None:
            return super().write_diagnostic_dump(name, data)
        os.makedirs(os.path.dirname(local), exist_ok=True)
        with open(local, "wb") as output:
            output.write(data)

    def get_title(self):
        try:
            return self._renpy().config.name
        except Exception:
            return ""

    def get_exe_path(self):
        return os.path.join(self._renpy().config.gamedir, self.asset_root)

    def get_host_working_directory(self):
        root = self.get_exe_path()
        return root if os.path.isdir(root) else self._renpy().config.gamedir

    def get_personal_path(self):
        path = self._renpy().config.savedir
        return os.path.join(path, "") if path else ""

    def get_data_path(self):
        savedir = self._renpy().config.savedir
        path = os.path.join(savedir, self._DATA_PATH_DIRECTORY) if savedir else ""
        return os.path.join(path, "savedata", "")

    def get_touch_devices(self):
        if self.get_os_name() in ("Android", "iOS"):
            return 0xC1  # Integrated touch, multitouch, and digitizer ready.
        return super().get_touch_devices()

    def note_key(self, code, pressed, *, repeat=False):
        if pressed:
            self._keys_down.add(code)
            if not repeat:
                self._keys_pressed.add(code)
        else:
            self._keys_down.discard(code)

    def clear_keys(self):
        self._keys_down.clear()
        self._keys_pressed.clear()
        self._physical_keys.clear()

    def note_keyboard_key(self, physical, code, pressed, *, repeat=False):
        # Keep the same VK on release even if Num Lock or the layout changed.
        if pressed:
            code = self._physical_keys.setdefault(physical, code)
        else:
            code = self._physical_keys.pop(physical, code)
        generic = MODIFIER_KEYS.get(code, code)
        for vk in {code, generic}:
            if pressed or not any(vk in (held, MODIFIER_KEYS.get(held)) for held in self._physical_keys.values()):
                self.note_key(vk, pressed, repeat=repeat)
        return generic

    def get_key_state(self, code, current=True):
        keys = self._keys_down if current else self._keys_pressed
        match = {key for key in keys if 0x1b0 <= key <= 0x1df} if code == 0x1df else keys.intersection((code,))
        if not current:
            keys.difference_update(match)
        return int(bool(match))

    def get_screen_size(self):
        from renpy import game

        config = self._renpy().config
        if self.get_os_name() == "Web":
            try:
                import emscripten
            except ImportError:
                return config.screen_width, config.screen_height
            return (emscripten.run_script_int("screen.width") or config.screen_width,
                    emscripten.run_script_int("screen.height") or config.screen_height)
        if game.interface is not None:
            displays = game.interface.get_display_layout()
            if displays:
                return tuple(displays[0][2:])
        return config.screen_width, config.screen_height

    def get_mouse_position(self):
        return self._renpy().get_mouse_pos()

    def get_display_metrics(self):
        width, height = self.get_screen_size()
        angle, bpp = 0, 0
        sdl = self._renpy().get_sdl_dll(3)
        if sdl is not None:
            from ctypes import POINTER, Structure, c_int, c_uint32

            class DisplayMode(Structure):
                _fields_ = [("display", c_uint32), ("format", c_uint32),
                            ("width", c_int), ("height", c_int)]

            primary = sdl.SDL_GetPrimaryDisplay
            primary.restype = c_uint32
            display = primary()
            if display:
                mode = sdl.SDL_GetDesktopDisplayMode
                mode.argtypes = (c_uint32,)
                mode.restype = POINTER(DisplayMode)
                result = mode(display)
                if result:
                    current = result.contents
                    width, height = current.width, current.height
                    bpp = (current.format & 0xff) * 8

                natural = sdl.SDL_GetNaturalDisplayOrientation
                current = sdl.SDL_GetCurrentDisplayOrientation
                natural.argtypes = current.argtypes = (c_uint32,)
                # SDL orientations ordered clockwise from landscape.
                orientations = (1, 3, 2, 4)
                start, end = natural(display), current(display)
                if start in orientations and end in orientations:
                    angle = 90 * ((orientations.index(end) - orientations.index(start)) % 4)
        orientation = 1 if width < height else 2 if width > height else 0
        return orientation, angle, bpp, width, height

    def get_window_position(self):
        from renpy import pygame

        renpy = self._renpy()
        window = pygame.display.get_window()
        if window is not None and not (renpy.mobile or renpy.emscripten or self.is_fullscreen()):
            return window.get_position()

    def get_display_monitors(self):
        from .window_host import display_monitors

        renpy = self._renpy()
        sdl = renpy.get_sdl_dll(3) if self.supports_desktop_host() else None
        return display_monitors(sdl, self.supports_windows_host())

    def get_fullscreen_modes(self):
        from .window_host import get_fullscreen_modes

        return get_fullscreen_modes(self._renpy().get_sdl_dll(3))

    def set_window_mask_region(self, region):
        from .window_host import set_window_mask_region

        set_window_mask_region(self.get_window_hwnd(), region)

    def set_window_client_edge(self, enabled):
        from .window_host import set_window_client_edge

        hwnd = self.get_window_hwnd()
        previous = set_window_client_edge(hwnd, enabled)
        if previous is not None and hwnd not in vars(self).setdefault("_legacy_window_edges", {}):
            self._legacy_window_edges[hwnd] = previous

    def set_window_vsync(self, enabled):
        sdl = self._renpy().get_sdl_dll(3)
        if sdl is None:
            return
        from ctypes import c_bool, c_int, c_void_p

        current = sdl.SDL_GL_GetCurrentContext
        current.restype = c_void_p
        current.argtypes = ()
        if current():
            interval = sdl.SDL_GL_SetSwapInterval
            interval.restype = c_bool
            interval.argtypes = (c_int,)
            interval(enabled)

    def set_window_message_dispatch(self, dispatch):
        self._window_message_dispatch = dispatch
        self._ensure_window_message_hook()

    def _ensure_window_message_hook(self):
        from .window_host import WINDOW_ATTACH, WINDOW_DETACH, set_window_message_dispatch, set_windows_cursor

        def receive(message, wparam, lparam):
            dispatch = getattr(self, "_window_message_dispatch", None)
            result = dispatch(message, wparam, lparam) if dispatch is not None else None
            cursor = getattr(self, "_windows_cursor_override", None)
            if result is None and cursor and message == 0x0020 and lparam & 0xffff == 1:
                set_windows_cursor(cursor)
                return 1
            return result

        hwnd = self.get_window_hwnd()
        if hwnd and hwnd != getattr(self, "_window_message_hwnd", None):
            close = getattr(self, "_window_message_hook", None)
            if close is not None:
                close()

            def detached():
                vars(self).pop("_window_message_hwnd", None)
                vars(self).pop("_window_message_hook", None)
                receive(WINDOW_DETACH, 0, hwnd)

            hook = set_window_message_dispatch(hwnd, receive, detached)
            if hook is not None:
                self._window_message_hwnd = hwnd
                self._window_message_hook = hook
                receive(WINDOW_ATTACH, 0, hwnd)

    def poll_window_message_hook(self):
        if getattr(self, "_window_message_dispatch", None) is not None and not getattr(self, "_window_message_hwnd", None):
            self._ensure_window_message_hook()

    def load_layer_cursor(self, cursor, data):
        from .window_host import load_cursor, load_windows_cursor

        renpy = self._renpy()
        if self.supports_windows_host():
            self.__dict__.setdefault("_windows_layer_cursors", {})[cursor] = load_windows_cursor(data)
            return
        sdl = None if renpy.mobile or renpy.emscripten else renpy.get_sdl_dll(3)
        handle = load_cursor(sdl, data)
        if handle is not None:
            self.__dict__.setdefault("_layer_cursors", {})[cursor] = handle

    def set_layer_cursor(self, cursor):
        from .window_host import set_cursor, set_windows_cursor

        renpy = self._renpy()
        if not (renpy.mobile or renpy.emscripten):
            native = getattr(self, "_windows_layer_cursors", {}).get(cursor)
            self._windows_cursor_override = native
            if native:
                self._ensure_window_message_hook()
                set_windows_cursor(native)
            else:
                set_cursor(renpy.get_sdl_dll(3), self.__dict__.setdefault("_layer_cursors", {}), cursor)

    def release_window_host(self):
        from .window_host import release_cursors, set_window_client_edge

        for hwnd, original in vars(self).pop("_legacy_window_edges", {}).items():
            set_window_client_edge(hwnd, original)
        close = vars(self).pop("_window_message_hook", None)
        if close is not None:
            close()
        vars(self).pop("_window_message_dispatch", None)
        vars(self).pop("_window_message_hwnd", None)
        vars(self).pop("_windows_cursor_override", None)
        cursors = vars(self).pop("_layer_cursors", {}).values()
        native = vars(self).pop("_windows_layer_cursors", {}).values()
        if cursors or native:
            release_cursors(self._renpy().get_sdl_dll(3), cursors, native)

    def set_window_position(self, position):
        from renpy import pygame

        renpy = self._renpy()
        window = pygame.display.get_window()
        if window is not None and not (renpy.mobile or renpy.emscripten):
            window.set_position(position)

    def get_window_hwnd(self):
        if not self.supports_windows_host():
            return 0
        renpy = self._renpy()
        window = renpy.get_sdl_window_pointer()
        sdl = renpy.get_sdl_dll(3)
        if window is None or sdl is None:
            return 0

        from ctypes import c_char_p, c_uint32, c_void_p

        properties = sdl.SDL_GetWindowProperties
        properties.argtypes = (c_void_p,)
        properties.restype = c_uint32
        pointer = sdl.SDL_GetPointerProperty
        pointer.argtypes = (c_uint32, c_char_p, c_void_p)
        pointer.restype = c_void_p
        return pointer(properties(window), b"SDL.window.win32.hwnd", None) or 0

    def _set_sdl_window_option(self, name, *arguments):
        renpy = self._renpy()
        if renpy.mobile or renpy.emscripten:
            return
        window = renpy.get_sdl_window_pointer()
        sdl = renpy.get_sdl_dll(3)
        if window is None or sdl is None:
            return
        from ctypes import c_bool, c_void_p

        operation = getattr(sdl, name)
        operation.argtypes = (c_void_p,) + (c_bool,) * len(arguments)
        operation.restype = c_bool
        operation(window, *arguments)

    def set_window_border_style(self, style):
        self._set_sdl_window_option("SDL_SetWindowBordered", style != 0)
        self._set_sdl_window_option("SDL_SetWindowResizable", style in (2, 5))

    def set_window_focusable(self, value):
        self._set_sdl_window_option("SDL_SetWindowFocusable", value)

    def set_window_stay_on_top(self, value):
        self._set_sdl_window_option("SDL_SetWindowAlwaysOnTop", value)

    def raise_window(self):
        self._set_sdl_window_option("SDL_RaiseWindow")

    def set_window_size_limits(self, minimum, maximum):
        renpy = self._renpy()
        if renpy.mobile or renpy.emscripten:
            return
        window = renpy.get_sdl_window_pointer()
        sdl = renpy.get_sdl_dll(3)
        if window is None or sdl is None:
            return

        from ctypes import POINTER, byref, c_bool, c_int, c_void_p

        top, left, bottom, right = (c_int() for _ in range(4))
        borders = sdl.SDL_GetWindowBordersSize
        borders.argtypes = (c_void_p,) + (POINTER(c_int),) * 4
        borders.restype = c_bool
        borders(window, byref(top), byref(left), byref(bottom), byref(right))
        padding = left.value + right.value, top.value + bottom.value
        min_size = tuple(max(1, value - pad) if value > 0 else 0 for value, pad in zip(minimum, padding))
        max_size = tuple(max(1, value - pad, lower) if value > 0 else 0
                         for value, pad, lower in zip(maximum, padding, min_size))
        set_min = sdl.SDL_SetWindowMinimumSize
        set_max = sdl.SDL_SetWindowMaximumSize
        set_min.argtypes = set_max.argtypes = (c_void_p, c_int, c_int)
        set_min.restype = set_max.restype = c_bool
        # Clear the old maximum before increasing a minimum past it.
        set_max(window, 0, 0)
        set_min(window, *min_size)
        set_max(window, *max_size)

    def set_mouse_position(self, x, y):
        self._renpy().set_mouse_pos(x, y)

    def set_window_caption(self, title):
        from renpy import game

        self._renpy().config.window_title = title
        if game.interface is not None:
            game.interface.set_window_caption()

    def set_mouse_cursor_visible(self, visible):
        self._krkr_script_cursor_visible = visible
        self._update_mouse_cursor_visibility()

    def set_menu_cursor_active(self, active):
        if self._krkr_menu_cursor_active != active:
            self._krkr_menu_cursor_active = active
            self._update_mouse_cursor_visibility()

    def _update_mouse_cursor_visibility(self):
        store = self._renpy().store
        if self._krkr_menu_cursor_active or not self._krkr_script_cursor_visible:
            if not hasattr(self, "_krkr_mouse_visible_before_override"):
                self._krkr_mouse_visible_before_override = store.mouse_visible
            visible = "always" if self._krkr_menu_cursor_active else False
            if store.mouse_visible != visible:
                store.mouse_visible = visible
        elif hasattr(self, "_krkr_mouse_visible_before_override"):
            store.mouse_visible = self._krkr_mouse_visible_before_override
            del self._krkr_mouse_visible_before_override

    def set_fullscreen(self, value):
        pref = self._renpy().store.Preference("display", "fullscreen" if value else "window")
        pref()

    def is_fullscreen(self):
        from renpy import game

        return bool(game.preferences.fullscreen)

    def set_window_client_size(self, size, *, initial=False):
        from renpy import exports as renpy

        if (renpy.mobile or renpy.emscripten or renpy.display.draw is None or self.is_fullscreen()
                or not renpy.get_renderer_info().get("resizable")):
            return False
        if initial and size == (renpy.config.screen_width, renpy.config.screen_height):
            return False
        renpy.set_physical_size(size)
        return True

    def show_version(self, information):
        self._renpy().show_screen("krkr_version_info", information=information)

    def quit(self, status=0):
        self._renpy().quit(status=status)


def _write_debug_log_file(path, text, clear):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb" if clear else "ab") as output:
        if output.tell() == 0:
            output.write(BOM_UTF16_LE)
        output.write(text.encode("utf-16-le", "surrogatepass"))


# ============================================================================
# Install host bindings.
# ============================================================================


def _fn(name, cb):
    return NativeFunction(name, cb)


def install_native(interp, backend):
    """Register the storage, video, and script services in the interpreter."""

    # ---------------- Storages ----------------
    storages = NativeObject()

    storages.set("isExist", _fn("isExist",
                                lambda this, a: backend.storage_exists(a[0]) if a else False))
    # KAG audio scripts test resource existence before opening a buffer.
    storages.set("isExistentStorage", _fn(
        "isExistentStorage",
        lambda this, a: backend.storage_exists(a[0]) if a else False))

    def _get_file(this, a):
        if not a:
            return None
        return backend.storage_read(a[0])

    def _open(this, a):
        if not a:
            return None
        name = to_str(a[0])
        mode = to_str(a[1]) if len(a) > 1 else "rb"
        data = backend.storage_read(name)
        if "b" not in mode:
            return decode_text(data, getattr(backend, "text_encoding", "auto")).text
        return data

    storages.set("getFile", _fn("getFile", _get_file))
    storages.set("open", _fn("open", _open))

    def _add_auto_path(this, a):
        return None

    storages.set("addAutoPath", _fn("addAutoPath", _add_auto_path))

    def _extract_path(this, a):
        if not a:
            return ""
        name = to_str(a[0]).replace("\\", "/")
        i = name.rfind("/")
        return name[:i + 1] if i >= 0 else ""

    storages.set("extractStoragePath", _fn("extractStoragePath", _extract_path))

    def _chop_ext(this, a):
        name = to_str(a[0]) if a else ""
        i = name.rfind(".")
        j = name.rfind("/")
        return name[:i] if i > j else name

    storages.set("chopStorageExt", _fn("chopStorageExt", _chop_ext))

    def _get_local_name(this, a):
        name = to_str(a[0]) if a else ""
        return name.rsplit("/", 1)[-1]

    storages.set("getLocalName", _fn("getLocalName", _get_local_name))

    interp.set_global("Storages", storages)

    # install_core supplies the System binding.

    # ---------------- VideoOverlay ----------------
    # Register the script-facing replacement for the krmovie.dll interface.
    video = NativeObject()

    def _v_open(this, a):
        if not a:
            return None
        name = to_str(a[0])
        backend.log("VideoOverlay.open(%s)" % name)
        return None

    def _v_play(this, a):
        if a:
            backend.play_movie(a[0])
        return None

    def _v_stop(this, a):
        backend.stop_movie()
        return None

    def _v_close(this, a):
        return None

    video.set("open", _fn("open", _v_open))
    video.set("play", _fn("play", _v_play))
    video.set("stop", _fn("stop", _v_stop))
    video.set("close", _fn("close", _v_close))
    video.set("visible", True)
    video.set("left", 0)
    video.set("top", 0)
    video.set("width", 0)
    video.set("height", 0)

    interp.set_global("VideoOverlay", video)

    # ---------------- Scripts ----------------
    scripts = NativeObject()
    scripts.set("textEncoding", getattr(backend, "text_encoding", "auto"))

    def _exec_storage(this, a):
        if not a:
            return None
        name = to_str(a[0])
        try:
            src = backend.storage_read(name)
        except Exception:
            backend.log("脚本不存在: %s" % name)
            return None
        interp.run_source(src, name, encoding=to_str(scripts.get("textEncoding")))
        return None

    def _eval(this, a):
        if not a:
            return None
        from .parser import parse_expression
        try:
            expr = parse_expression(to_str(a[0]))
        except Exception as e:
            backend.log("Scripts.eval 解析失败: %r" % (e,))
            return None
        return interp.eval(expr, interp.global_scope)

    scripts.set("execStorage", _fn("execStorage", _exec_storage))
    scripts.set("eval", _fn("eval", _eval))
    scripts.set("exec", _fn("exec", _eval))

    interp.set_global("Scripts", scripts)

    # ---------------- SaveData ----------------
    save_data = NativeObject()

    def _sd_save(this, a):
        return None

    def _sd_load(this, a):
        return None

    def _sd_exist(this, a):
        return False

    def _sd_del(this, a):
        return None

    save_data.set("note", _fn("note", lambda this, a: None))
    save_data.set("save", _fn("save", _sd_save))
    save_data.set("load", _fn("load", _sd_load))
    save_data.set("exist", _fn("exist", _sd_exist))
    save_data.set("del", _fn("del", _sd_del))

    interp.set_global("SaveData", save_data)

    return interp
