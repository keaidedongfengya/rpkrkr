"""Legacy storage plugins over the active game storage backend."""

import hashlib
import os
import shutil
import stat

from . import PythonPlugin
from .legacy_parsers import require
from .tjs import NULL, TjsArray, TjsObject, TjsRuntimeError, file_storage_name, to_int, to_str


def _dirlist(context):
    def get_dir_list(this, args):
        require(args, 1, "getDirList")
        name = to_str(args[0])
        if context.storage.host_storage_unavailable(name):
            return TjsArray()
        if not name.endswith("/"):
            raise TjsRuntimeError("'/' must be specified at the end of given directory name.")
        try:
            entries = context.storage.storage_directory(name)
        except (OSError, ValueError) as error:
            raise TjsRuntimeError("Directory not found.") from error
        return TjsArray(["./", "../", *entries])

    return get_dir_list


def install_dirlist(context):
    context.function("getDirList", _dirlist(context))


_FILETIME_EPOCH = 116444736000000000
_FILE_ATTRIBUTES = {"READONLY": 0x01, "HIDDEN": 0x02, "SYSTEM": 0x04, "DIRECTORY": 0x10,
                    "ARCHIVE": 0x20, "NORMAL": 0x80, "TEMPORARY": 0x100}


def install_fstat(context):
    storage = context.storage
    tjs = context.tjs

    def local_path(name, *, writable=False):
        name = to_str(name)
        if not name or ">" in name or not storage.supports_desktop_host():
            return None
        try:
            return storage.storage_local_path(name, writable=writable)
        except (OSError, ValueError):
            return None

    def placed_name(name):
        return storage.find_storage(name) or name

    def get_time(this, args, include_size=False):
        require(args, 1, "Storages.fstat" if include_size else "Storages.getTime")
        if not storage.supports_desktop_host():
            return None
        name = to_str(args[0])
        placed = placed_name(name) if include_size else name
        path = local_path(placed)
        try:
            info = os.stat(path) if path else None
        except OSError:
            info = None
        if info is None:
            if include_size:
                try:
                    with storage.storage_open(placed) as stream:
                        size = stream.seek(0, os.SEEK_END)
                except (OSError, KeyError, ValueError):
                    pass
                else:
                    result = TjsObject()
                    result.set("size", size)
                    return result
            raise TjsRuntimeError("cannot open : " + name)
        date = tjs.get_global("Date")
        result = TjsObject()
        timestamps = (info.st_mtime_ns, getattr(info, "st_birthtime_ns", info.st_ctime_ns), info.st_atime_ns)
        for key, timestamp in zip(("mtime", "ctime", "atime"), timestamps):
            value = TjsObject(date)
            tjs.call_function(tjs.get_member(value, "setTime"), value, [timestamp // 1_000_000])
            result.set(key, value)
        if include_size and not stat.S_ISDIR(info.st_mode):
            result.set("size", info.st_size)
        return result

    def set_time(this, args):
        require(args, 2, "Storages.setTime")
        path = local_path(args[0], writable=True)
        if path is None:
            return 0
        times = {}
        for key in ("ctime", "atime", "mtime"):
            value = tjs.get_member(args[1], key)
            if isinstance(value, TjsObject) and "Date" in tjs.class_instance_names(value):
                milliseconds = tjs.call_function(tjs.get_member(value, "getTime"), value, [])
                times[key] = to_int(milliseconds) * 1_000_000
        try:
            if storage.supports_windows_host():
                from .legacy_windows_files import set_file_times
                return int(set_file_times(path, times, _FILETIME_EPOCH))
            info = os.stat(path)
            if "atime" not in times and "mtime" not in times:
                return int("ctime" not in times)
            os.utime(path, ns=(times.get("atime", info.st_atime_ns), times.get("mtime", info.st_mtime_ns)))
            return 1
        except (OSError, OverflowError, ValueError):
            return 0

    def modified(this, args):
        require(args, 1, "Storages.getLastModifiedFileTime")
        path = local_path(args[0])
        try:
            return os.stat(path).st_mtime_ns // 100 + _FILETIME_EPOCH if path else 0
        except OSError:
            return 0

    def set_modified(this, args):
        require(args, 2, "Storages.setLastModifiedFileTime")
        path = local_path(args[0], writable=True)
        if not path:
            return 0
        try:
            os.utime(path, ns=(os.stat(path).st_atime_ns, (to_int(args[1]) - _FILETIME_EPOCH) * 100))
        except (OSError, OverflowError):
            return 0
        return 1

    def md5(this, args):
        require(args, 1, "Storages.getMD5HashString")
        name = to_str(args[0])
        if storage.host_storage_unavailable(name):
            return ""
        digest = hashlib.md5(usedforsecurity=False)
        try:
            with storage.storage_open(placed_name(name)) as stream:
                for block in iter(lambda: stream.read(16384), b""):
                    digest.update(block)
        except (OSError, KeyError, ValueError) as error:
            raise TjsRuntimeError("cannot open : " + name) from error
        return digest.hexdigest()

    def export_file(this, args):
        require(args, 2, "Storages.exportFile")
        source, destination = map(to_str, args[:2])
        if storage.host_storage_unavailable(source) or storage.host_storage_unavailable(destination):
            return
        try:
            data = storage.storage_read(placed_name(source))
        except (OSError, KeyError, ValueError) as error:
            raise TjsRuntimeError("cannot open readfile: " + source) from error
        try:
            storage.storage_write(destination, data)
        except (OSError, ValueError) as error:
            raise TjsRuntimeError("cannot open storefile: " + destination) from error

    def local_operation(name, action, count, directory=False, search_source=False, creates=False):
        def run(this, args):
            require(args, count, "Storages." + name)
            if not storage.supports_desktop_host():
                return 0
            if directory and not to_str(args[0]).replace("\\", "/").endswith("/"):
                raise TjsRuntimeError("'/' must be specified at the end of given directory name.")
            names = [to_str(arg) for arg in args[:count]]
            if search_source:
                names[0] = placed_name(names[0])
            try:
                if name == "deleteFile" and storage.storage_has_game_file(names[0]):
                    storage.storage_delete(names[0])
                    return 1
                if name == "moveFile" and storage.storage_has_game_file(names[0]):
                    return int(storage.storage_move_game_file(*names))
                paths = [local_path(value, writable=True) for value in names]
                if not all(paths):
                    return 0
                if creates:
                    storage.prepare_local_destination(names[-1], paths[-1])
                return int(action(*paths) is not False)
            except (OSError, ValueError):
                return 0
        return run

    def move(source, destination):
        if os.path.lexists(destination):
            return False
        os.rename(source, destination)

    def copy_file(this, args):
        require(args, 3, "Storages.copyFile")
        if not storage.supports_desktop_host():
            return 0
        source_name, destination_name = placed_name(to_str(args[0])), to_str(args[1])
        if storage.storage_has_game_file(source_name) or storage.storage_has_game_file(destination_name):
            if to_int(args[2]) and storage.storage_exists(destination_name):
                return 0
            try:
                with storage.storage_open(source_name) as src, storage.storage_output(destination_name) as dst:
                    shutil.copyfileobj(src, dst, 1024 * 1024)
                return 1
            except (OSError, ValueError):
                return 0
        source = local_path(source_name)
        destination = local_path(destination_name, writable=True)
        if not source or not destination:
            return 0
        try:
            storage.prepare_local_destination(to_str(args[1]), destination)
            if to_int(args[2]):
                with open(source, "rb") as src, open(destination, "xb") as dst:
                    shutil.copyfileobj(src, dst)
            else:
                shutil.copy2(source, destination)
        except (OSError, ValueError):
            return 0
        return 1

    def exists_dir(this, args):
        require(args, 1, "Storages.isExistentDirectory")
        name = to_str(args[0])
        if storage.host_storage_unavailable(name):
            return 0
        if not name.endswith("/"):
            raise TjsRuntimeError("'/' must be specified at the end of given directory name.")
        path = local_path(name)
        if path and os.path.isdir(path):
            return 1
        try:
            storage.storage_directory(name)
        except (OSError, ValueError):
            return 0
        return 1

    def exists_exact(this, args):
        require(args, 1, "Storages.isExistentStorageNoSearchNoNormalize")
        return int(storage.storage_exists(to_str(args[0])))

    def attributes(this, args):
        require(args, 1, "Storages.getFileAttributes")
        if not storage.supports_windows_host():
            return 0
        from .legacy_windows_files import get_attributes
        path = local_path(args[0])
        return get_attributes(path) if path else 0xffffffff

    def change_attributes(set_bits):
        def run(this, args):
            require(args, 2, "Storages.setFileAttributes" if set_bits else "Storages.resetFileAttributes")
            if not storage.supports_windows_host():
                return 0
            from .legacy_windows_files import get_attributes, set_attributes
            path = local_path(args[0])
            if not path:
                return 0
            old = get_attributes(path)
            if old == 0xffffffff:
                return 0
            mask = to_int(args[1]) & (sum(_FILE_ATTRIBUTES.values()) ^ _FILE_ATTRIBUTES["DIRECTORY"])
            return int(set_attributes(path, old | mask if set_bits else old & ~mask))
        return run

    def display_name(this, args):
        require(args, 1, "Storages.getDisplayName")
        if not storage.supports_windows_host():
            return ""
        if storage.storage_has_game_file(to_str(args[0])):
            return to_str(args[0]).replace("\\", "/").rsplit("/", 1)[-1]
        from .legacy_windows_files import get_display_name
        path = local_path(args[0])
        if not path:
            return ""
        result = get_display_name(path)
        if result is None:
            raise TjsRuntimeError("SHGetFileInfo failed")
        return result

    def select_directory(this, args):
        require(args, 1, "Storages.selectDirectory")
        if not storage.supports_windows_host():
            return 0
        from .legacy_windows_files import select_folder
        params = args[0]
        if not isinstance(params, TjsObject) or params is NULL:
            raise TjsRuntimeError("Storages.selectDirectory requires an options object")
        window = tjs.get_member(params, "window")
        owner = to_int(tjs.get_member(window, "HWND")) if window not in (None, NULL) else 0
        initial = local_path(tjs.get_member(params, "name"))
        root = local_path(tjs.get_member(params, "rootDir"))
        title = to_str(tjs.get_member(params, "title"))
        chosen = select_folder(owner, initial, root, title)
        if chosen is None:
            return 0
        tjs.set_member(params, "name", file_storage_name(chosen))
        return 1

    methods = {"fstat": lambda this, args: get_time(this, args, True), "getTime": get_time,
               "setTime": set_time, "getFileAttributes": attributes, "getDisplayName": display_name,
               "setFileAttributes": change_attributes(True), "resetFileAttributes": change_attributes(False),
               "selectDirectory": select_directory,
               "getLastModifiedFileTime": modified, "setLastModifiedFileTime": set_modified,
               "getMD5HashString": md5, "exportFile": export_file, "dirlist": _dirlist(context),
               "isExistentDirectory": exists_dir, "isExistentStorageNoSearchNoNormalize": exists_exact,
               "copyFile": copy_file, "deleteFile": local_operation("deleteFile", os.unlink, 1, search_source=True),
               "moveFile": local_operation("moveFile", move, 2, creates=True),
               "createDirectory": local_operation("createDirectory", os.mkdir, 1, directory=True, creates=True),
               "removeDirectory": local_operation("removeDirectory", os.rmdir, 1, directory=True)}
    for name, callback in methods.items():
        context.method("Storages." + name, callback)
    for name, flag in _FILE_ATTRIBUTES.items():
        context.export("FILE_ATTRIBUTE_" + name, flag)


PLUGINS = (
    PythonPlugin("dirlist.dll", install_dirlist),
    PythonPlugin("fstat.dll", install_fstat),
)
