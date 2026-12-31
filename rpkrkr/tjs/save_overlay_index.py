"""Short-lived directory snapshots for writable overlays and loose files."""

from contextlib import closing
from functools import lru_cache
import os
import re
import stat

if os.name == "nt":
    from nt import lstat as _WINDOWS_LSTAT
else:
    _WINDOWS_LSTAT = None


_OVERLAY_DIRECTORIES = frozenset(("krkr-game-files", "krkr-host-files"))
_MAX_DIRECTORIES = 32
_MAX_ENTRIES = 512
_MAX_MISSING_PARENTS = 128
_MAX_MISSING_PATHS = 512
_MAX_SAVE_ROOTS = 16
_UNREAD = object()
_WINDOWS_SPECIAL = re.compile(r'[<>:"|?*\x00-\x1f]|[ .]$')
_WINDOWS_DEVICE = re.compile(r"CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³]|CONIN\$|CONOUT\$", re.I)
_DOS_SHORT_NAME = re.compile(r"[^ .]{1,8}(?:\.[^ .]{1,3})?")


@lru_cache(maxsize=1)
def _windows_directory_api():
    import ctypes
    from ctypes import wintypes

    class FindData(ctypes.Structure):
        _fields_ = [
            ("attributes", wintypes.DWORD),
            ("created", wintypes.FILETIME),
            ("accessed", wintypes.FILETIME),
            ("written", wintypes.FILETIME),
            ("size_high", wintypes.DWORD),
            ("size_low", wintypes.DWORD),
            ("reserved0", wintypes.DWORD),
            ("reserved1", wintypes.DWORD),
            ("name", wintypes.WCHAR * 260),
            ("short_name", wintypes.WCHAR * 14),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    first = kernel.FindFirstFileW
    first.argtypes = (wintypes.LPCWSTR, ctypes.POINTER(FindData))
    first.restype = wintypes.HANDLE
    following = kernel.FindNextFileW
    following.argtypes = (wintypes.HANDLE, ctypes.POINTER(FindData))
    following.restype = wintypes.BOOL
    close = kernel.FindClose
    close.argtypes = (wintypes.HANDLE,)
    close.restype = wintypes.BOOL
    drive_type = kernel.GetDriveTypeW
    drive_type.argtypes = (wintypes.LPCWSTR,)
    drive_type.restype = wintypes.UINT
    return FindData, first, following, close, drive_type


def _windows_entries(path):
    import ctypes

    data_type, first, following, close, _ = _windows_directory_api()
    data = data_type()
    pointer = ctypes.byref(data)
    handle = first(os.path.join(path, "*"), pointer)
    if handle == ctypes.c_void_p(-1).value:
        code = ctypes.get_last_error()
        if code == 2:  # ERROR_FILE_NOT_FOUND, no entries matched the wildcard.
            return
        raise ctypes.WinError(code)
    try:
        while True:
            if data.name not in (".", ".."):
                yield data.name, data.short_name
            if not following(handle, pointer):
                code = ctypes.get_last_error()
                if code != 18:  # ERROR_NO_MORE_FILES
                    raise ctypes.WinError(code)
                break
    finally:
        close(handle)


def _fixed_windows_drive(drive):
    try:
        return _windows_directory_api()[-1](drive + os.sep) == 3
    except (AttributeError, ImportError, OSError, ValueError):
        return False


@lru_cache(maxsize=1)
def _windows_file_attributes_api():
    import ctypes
    from ctypes import wintypes

    attributes = ctypes.WinDLL("kernel32", use_last_error=True).GetFileAttributesW
    attributes.argtypes = (wintypes.LPCWSTR,)
    attributes.restype = wintypes.DWORD
    return attributes, ctypes.get_last_error


def _read_windows_overlay_root_names(path):
    """Avoid a directory stat when the exact local namespace name is absent."""
    if (os.lstat is _WINDOWS_LSTAT and len(path) < 260
            and (path.isascii() or len(path.encode("utf-16-le", "surrogatepass")) < 520)):
        try:
            attributes, last_error = _windows_file_attributes_api()
            if (attributes(path) == 0xFFFFFFFF and last_error() == 2  # ERROR_FILE_NOT_FOUND
                    and os.lstat is _WINDOWS_LSTAT):
                return frozenset()
        except (AttributeError, ImportError, OSError, ValueError):
            pass
    return _read_names(path)


@lru_cache(maxsize=512)
def _ordinary_windows_overlay_parent(relative):
    relative = _native_separators(relative).removeprefix(os.sep).rstrip(os.sep)
    return bool(relative) and all(_ordinary_component(component) for component in relative.split(os.sep))


def _posix_entries(path):
    with os.scandir(path) as entries:
        for entry in entries:
            yield (entry.name,)


def _directory_stamp(info):
    return info.st_dev, info.st_ino, info.st_mode, info.st_ctime_ns, info.st_mtime_ns, info.st_size


def _read_names(path):
    """Return names, or None if enumeration cannot prove a name absent."""
    try:
        before = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return frozenset()
    except (OSError, ValueError):
        return None
    # Let direct probes resolve symbolic links and reparse points.
    if (stat.S_ISLNK(before.st_mode)
            or getattr(before, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        return None
    if not stat.S_ISDIR(before.st_mode):
        return frozenset()
    names = set()
    try:
        entries = _windows_entries(path) if os.name == "nt" else _posix_entries(path)
        with closing(entries):
            for index, entry_names in enumerate(entries):
                if index == _MAX_ENTRIES:
                    return None
                for name in entry_names:
                    if not name.isascii():
                        # Use the filesystem's comparison rules for Unicode.
                        return None
                    if name:
                        names.add(name.lower())
        if _directory_stamp(before) == _directory_stamp(os.lstat(path)):
            return names
    except (AttributeError, ImportError, OSError, ValueError):
        pass
    return None


def _ordinary_component(name):
    if name in ("", ".", "..") or (name.startswith("..") and name.lower() == "..namedfork"):
        return False
    if os.name != "nt":
        return "\0" not in name
    return (_WINDOWS_SPECIAL.search(name) is None
            and _WINDOWS_DEVICE.fullmatch(name.partition(".")[0].rstrip(" ")) is None)


def _native_separators(path):
    return path.replace(os.altsep, os.sep) if os.altsep else path


def _possible_name(names, name):
    if not names:
        return names is None
    # Some mounted volumes also resolve DOS aliases on POSIX.
    return (not name.isascii() or name.lower() in names
            or bool(os.name != "nt" and _DOS_SHORT_NAME.fullmatch(name)))


def _overlay_name_keys(key, windows):
    first, sep, tail = key.removeprefix("@savedir/").partition("/")
    if (not first.isascii() or not _ordinary_component(first)
            or "\\" in key or "//" in key or key.endswith("/") or "/./" in key or "/../" in key
            or tail in (".", "..")):
        return None
    host = first.lower()
    game = host + (".dir" if sep else ".save")
    return (game, host, not windows and _DOS_SHORT_NAME.fullmatch(game) is not None,
            not windows and _DOS_SHORT_NAME.fullmatch(host) is not None)


# Cache only syntax. The set of existing names still comes from a new snapshot.
_cached_overlay_name_keys = lru_cache(maxsize=512)(_overlay_name_keys)


class SaveOverlayIndex:
    """Share absent filename checks within a single asset resolution.

    Every new lookup reads the current directory even on filesystems with
    coarse metadata timestamps.
    """

    def __init__(self):
        self._generation = object()

    def clear(self):
        self._generation = object()

    def overlay_top_level(self, directories, game_folder, host_folder):
        """Return a fresh negative hint for the two writable namespaces."""
        if len(directories) > _MAX_SAVE_ROOTS:
            return None
        generation = self._generation
        game_names = set()
        host_names = set()
        local_drives = {}
        windows = os.name == "nt"
        standard_folders = (windows and type(game_folder) is str and type(host_folder) is str
                            and game_folder in _OVERLAY_DIRECTORIES and host_folder in _OVERLAY_DIRECTORIES)
        for directory in directories:
            if not isinstance(directory, str) or not os.path.isabs(directory):
                return None
            read_names = _read_names
            if windows:
                drive, relative = os.path.splitdrive(directory)
                if len(drive) != 2 or drive[1] != ":":
                    return None
                if drive not in local_drives:
                    local_drives[drive] = _fixed_windows_drive(drive)
                if not local_drives[drive]:
                    return None
                if (standard_folders and type(directory) is str and drive[0].isascii() and drive[0].isalpha()
                        and len(relative) < 260 and _ordinary_windows_overlay_parent(relative)):
                    read_names = _read_windows_overlay_root_names
            game = read_names(os.path.join(directory, game_folder))
            if game is None:
                return None
            host = read_names(os.path.join(directory, host_folder))
            if host is None:
                return None
            game_names.update(game)
            host_names.update(host)

        def may_contain(key):
            if generation is not self._generation:
                return True
            prepare = _cached_overlay_name_keys if type(key) is str and len(key) <= 512 else _overlay_name_keys
            keys = prepare(key, windows)
            if keys is None:
                return True
            game, host, game_dos, host_dos = keys
            return (game in game_names or host in host_names
                    or (game_dos and bool(game_names)) or (host_dos and bool(host_names)))

        return may_contain

    def loose_file_probe(self, loose_roots):
        generation = self._generation
        missing_files = set()
        root_children = {}
        prefixes = []
        local_drives = {}
        for root in loose_roots:
            root = _native_separators(os.fspath(root)).rstrip(os.sep)
            drive, relative = os.path.splitdrive(root)
            if not os.path.isabs(root) or relative in ("", os.sep):
                continue
            if os.name == "nt":
                if len(drive) != 2 or not drive[0].isascii() or not drive[0].isalpha():
                    continue
                if drive not in local_drives:
                    local_drives[drive] = _fixed_windows_drive(drive)
                if not local_drives[drive]:
                    continue
            prefixes.append(root + os.sep)
        prefixes.sort(key=len, reverse=True)

        def probe(path):
            nonlocal generation
            if generation is not self._generation:
                generation = self._generation
                missing_files.clear()
                root_children.clear()

            key = _native_separators(path)
            if key in missing_files:
                return False if generation is self._generation else None
            for prefix in prefixes:
                if key.startswith(prefix):
                    break
            else:
                return None

            relative = key[len(prefix):]
            child, sep, tail = relative.partition(os.sep)
            absent = False
            if sep and _ordinary_component(child):
                top = prefix + child
                if top not in root_children and len(root_children) < _MAX_DIRECTORIES:
                    try:
                        os.lstat(top)
                    except (FileNotFoundError, NotADirectoryError):
                        root_children[top] = True
                    except (OSError, ValueError):
                        pass
                    else:
                        root_children[top] = False
                absent = root_children.get(top, False) and all(
                    _ordinary_component(component) for component in tail.split(os.sep))

            result = False if absent else os.path.isfile(path)
            if not result and len(missing_files) < _MAX_MISSING_PATHS and generation is self._generation:
                missing_files.add(key)
            return result if generation is self._generation else None

        return probe

    def lookup(self, *, loose_roots=()):
        """Return a predicate whose False result makes a file probe unnecessary."""
        generation = self._generation
        snapshots = {}
        local_drives = {}
        missing_parents = set()
        missing_paths = set()
        # Exact prefix matching also works when a volume supports case-sensitive
        # directories. Ren'Py constructs these paths from the search roots.
        loose_prefixes = []
        for root in loose_roots:
            root = _native_separators(os.fspath(root)).rstrip(os.sep)
            if os.path.isabs(root) and os.path.splitdrive(root)[1] not in ("", os.sep):
                loose_prefixes.append(root + os.sep)
        loose_prefixes.sort(key=len, reverse=True)

        def missing(path):
            if generation is not self._generation:
                return True
            if len(missing_paths) < _MAX_MISSING_PATHS:
                missing_paths.add(path)
            return False

        def may_contain(path):
            nonlocal generation
            if generation is not self._generation:
                generation = self._generation
                snapshots.clear()
                local_drives.clear()
                missing_parents.clear()
                missing_paths.clear()

            path = _native_separators(os.fspath(path))
            if path in missing_paths:
                return generation is not self._generation
            file_parent, separator, leaf = path.rpartition(os.sep)
            if not separator or not _ordinary_component(leaf):
                return True
            if file_parent in missing_parents:
                return missing(path)
            names = snapshots.get(file_parent, _UNREAD)
            if names is not _UNREAD:
                return _possible_name(names, leaf) or missing(path)

            drive, relative = os.path.splitdrive(path)
            if not relative.startswith(os.sep):
                return True
            if os.name == "nt":
                if len(drive) != 2 or not drive[0].isascii() or not drive[0].isalpha():
                    return True
                if drive not in local_drives:
                    # Keep network shares and removable media on direct probes.
                    local_drives[drive] = _fixed_windows_drive(drive)
                if not local_drives[drive]:
                    return True

            components = relative[1:].split(os.sep)
            if any(part in ("", ".", "..", "..namedfork") for part in components):
                return True
            for index, component in enumerate(components[:-1]):
                if component.lower() in _OVERLAY_DIRECTORIES:
                    parent = drive + os.sep + os.sep.join(components[:index])
                    components = components[index:]
                    break
            else:
                for prefix in loose_prefixes:
                    if path.startswith(prefix):
                        parent = prefix[:-1]
                        components = path[len(prefix):].split(os.sep)
                        # Probe the first named directory directly. A file in a
                        # search root's subtree cannot require enumerating its
                        # siblings, which can include thousands of SDK files.
                        if len(components) > 1 and _ordinary_component(components[0]):
                            parent = prefix + components[0]
                            components = components[1:]
                        break
                else:
                    return True

            for index, component in enumerate(components):
                if not _ordinary_component(component):
                    return True
                if parent not in snapshots:
                    if len(snapshots) >= _MAX_DIRECTORIES:
                        return True
                    snapshots[parent] = _read_names(parent)
                names = snapshots[parent]
                if names is None:
                    return True
                if not _possible_name(names, component):
                    if index < len(components) - 1 and len(missing_parents) < _MAX_MISSING_PARENTS:
                        missing_parents.add(file_parent)
                    return missing(path)
                parent = os.path.join(parent, component)
            return True

        return may_contain
