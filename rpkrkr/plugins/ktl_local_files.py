"""KTL.LocalFiles 0.3 compatibility for the engine's local and save storage."""

import os
import secrets
import shutil
import stat
import tempfile

from . import PythonPlugin
from .tjs import NativeClass, TjsArray, TjsObject, TjsRuntimeError, to_bool, to_int, utf16_units


# The interface follows Bolero MURAKAMI's KTL LocalFiles and Boost.Filesystem v3.
_TYPE_NAMES = ("StatusError", "FileNotFound", "RegularFile", "DirectoryFile", "SymlinkFile",
               "BlockFile", "CharacterFile", "FIFOFile", "SocketFile", "ReparseFile", "TypeUnknown")
_STATUS_ERROR, _MISSING, _REGULAR, _DIRECTORY, _SYMLINK = range(5)
_FILE_TYPES = {
    stat.S_IFREG: _REGULAR, stat.S_IFDIR: _DIRECTORY, stat.S_IFLNK: _SYMLINK,
    stat.S_IFBLK: 5, stat.S_IFCHR: 6, stat.S_IFIFO: 7, stat.S_IFSOCK: 8,
}
_MASK, _UNKNOWN_PERMS = 0o7777, 0xffff
_ADD, _REMOVE, _SYMLINK_PERMS = 0x1000, 0x2000, 0x4000
_PERMISSIONS = {
    "NoPerms": 0, "OwnerRead": 0o400, "OwnerWrite": 0o200, "OwnerExe": 0o100,
    "OwnerAll": 0o700, "GroupRead": 0o40, "GroupWrite": 0o20, "GroupExe": 0o10,
    "GroupAll": 0o70, "OthersRead": 4, "OthersWrite": 2, "OthersExe": 1,
    "OthersAll": 7, "AllAll": 0o777, "UIDOnExe": 0o4000, "GIDOnExe": 0o2000,
    "StickyBit": 0o1000, "PermsMask": _MASK, "PermsNotKnown": _UNKNOWN_PERMS,
    "AddPerms": _ADD, "RemovePerms": _REMOVE, "SymlinkPerms": _SYMLINK_PERMS,
}
_CHUNK = 1024 * 1024


def _dictionary(tjs, **values):
    result = tjs.construct("Dictionary", [])
    for key, value in values.items():
        tjs.set_member(result, key, value)
    return result


def _copy_file(source, target):
    if not os.path.isfile(source):
        raise OSError("Expected a regular file", source)
    with open(source, "rb") as reader, open(target, "xb") as writer:
        shutil.copyfileobj(reader, writer, _CHUNK)
    shutil.copystat(source, target)


def _copy_directory(source, target):
    info = os.stat(source)
    if not stat.S_ISDIR(info.st_mode):
        raise NotADirectoryError(source)
    os.mkdir(target, stat.S_IMODE(info.st_mode))


def _copy_symlink(source, target):
    link = os.readlink(source)
    # Windows preserves the type even when the link is dangling.
    flags = getattr(os.lstat(source), "st_file_attributes", 0)
    os.symlink(link, target, target_is_directory=bool(flags & stat.FILE_ATTRIBUTE_DIRECTORY))


def _copy_path(source, target):
    kind = stat.S_IFMT(os.lstat(source).st_mode)
    action = {stat.S_IFREG: _copy_file, stat.S_IFDIR: _copy_directory, stat.S_IFLNK: _copy_symlink}.get(kind)
    if action is None:
        raise OSError("Unsupported file type", source)
    action(source, target)


def _create_directory(path, parents=False):
    try:
        (os.makedirs if parents else os.mkdir)(path)
    except FileExistsError:
        if not os.path.isdir(path):
            raise
        return 0
    return 1


def _remove_path(path, recursive=False):
    try:
        mode = os.lstat(path).st_mode
        if os.path.isjunction(path):
            os.rmdir(path)
        elif stat.S_ISDIR(mode):
            if not recursive:
                os.rmdir(path)
            else:
                count = 1
                for parent, directories, files in os.walk(path, followlinks=False):
                    count += len(directories) + len(files)
                    directories[:] = [part for part in directories
                                      if not os.path.isjunction(os.path.join(parent, part))]
                shutil.rmtree(path)
                return count
        else:
            os.unlink(path)
    except (FileNotFoundError, NotADirectoryError):
        return 0
    return 1


def _unique_path(model="%%%%-%%%%-%%%%-%%%%"):
    return "".join(secrets.choice("0123456789abcdef") if char == "%" else char for char in model)


class _LocalFiles:
    def __init__(self, context):
        self.storage = context.storage
        self.tjs = context.tjs

    def _check_name(self, name):
        if (not name or ">" in name or self.storage.is_zip_storage(name)
                or self.storage.plugin_storage_scheme(name)):
            raise OSError("Not a local storage name", name)

    def _path(self, name, *, writable=False, create=False):
        self._check_name(name)
        if not self.storage.supports_desktop_host():
            return None
        path = self.storage.storage_local_path(name, writable=writable)
        if path is None:
            raise OSError("Local storage is unavailable", name)
        if create:
            self.storage.prepare_local_destination(name, path)
        return path

    def _info(self, name, *, follow=True):
        path = self._path(name)
        if path is None:
            return None, None
        try:
            return path, os.stat(path, follow_symlinks=follow)
        except (FileNotFoundError, NotADirectoryError):
            return path, None

    def file_status(self, name, *, follow=True):
        path, info = self._info(name, follow=follow)
        if info is None:
            if path is None:
                if self.storage.storage_has_game_file(name):
                    return _REGULAR, 0o666
                return _STATUS_ERROR, _UNKNOWN_PERMS
            return _MISSING, 0
        kind = _FILE_TYPES.get(stat.S_IFMT(info.st_mode), 10)
        mode = stat.S_IMODE(info.st_mode)
        if self.storage.supports_windows_host():
            if kind != _SYMLINK and info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                kind = 9
            readonly = info.st_file_attributes & stat.FILE_ATTRIBUTE_READONLY
            mode = 0o444 if readonly else 0o666
            if os.path.splitext(path)[1].lower() in (".exe", ".com", ".bat", ".cmd"):
                mode |= 0o111
        return kind, mode

    def pair(self, source, target, action, *, writes_source=False):
        first = self._path(source, writable=writes_source)
        second = self._path(target, writable=True, create=True)
        if first is not None and second is not None:
            action(first, second)

    def copy(self, source, target, action):
        self._check_name(source)
        self._check_name(target)
        if self.storage.storage_has_game_file(target):
            raise FileExistsError(target)
        if action is not _copy_directory and action is not _copy_symlink and self.storage.storage_has_game_file(source):
            if self.storage.storage_exists(target):
                raise FileExistsError(target)
            if self.storage.host_storage_unavailable(target):
                return
            with self.storage.storage_output(target) as writer:
                with self.storage.storage_open(source) as reader:
                    shutil.copyfileobj(reader, writer, _CHUNK)
            return
        self.pair(source, target, action)

    def create_directory(self, name, *, parents=False):
        path = self._path(name, writable=True, create=True)
        return _create_directory(path, parents) if path is not None else 0

    def equivalent(self, first, second):
        a, first_info = self._info(first)
        b, second_info = self._info(second)
        if a is None or b is None:
            return int(first == second and self.storage.storage_has_game_file(first))
        if first_info is None and second_info is None:
            raise FileNotFoundError(first)
        return int(first_info is not None and second_info is not None and os.path.samestat(first_info, second_info))

    def file_size(self, name, *, empty=False):
        path = self._path(name)
        if path is None:
            if not self.storage.storage_has_game_file(name):
                return 0
            with self.storage.storage_open(name) as stream:
                size = stream.seek(0, os.SEEK_END)
        else:
            info = os.stat(path)
            if empty and stat.S_ISDIR(info.st_mode):
                with os.scandir(path) as entries:
                    return int(next(entries, None) is None)
            if not empty and not stat.S_ISREG(info.st_mode):
                raise OSError("Expected a regular file", name)
            size = info.st_size
        return int(size == 0) if empty else size

    def stat_field(self, name, field):
        path = self._path(name)
        if path is None:
            return 0
        info = os.stat(path)
        return info.st_nlink if field == "links" else int(info.st_mtime)

    def set_timestamp(self, name, timestamp):
        path = self._path(name, writable=True)
        if path is not None:
            os.utime(path, ns=(os.stat(path).st_atime_ns, to_int(timestamp) * 1_000_000_000))

    def permissions(self, name, flags):
        path = self._path(name, writable=True)
        if path is None:
            return
        flags = to_int(flags)
        add, remove = flags & _ADD, flags & _REMOVE
        if add and remove:
            return
        bits = flags & _MASK
        if self.storage.supports_windows_host():
            from .legacy_windows_files import get_attributes, set_attributes

            if (add or remove) and not bits & 0o222:
                return
            attrs = get_attributes(path)
            readonly = stat.FILE_ATTRIBUTE_READONLY
            changed = attrs | readonly if remove or not bits & 0o222 else attrs & ~readonly
            if attrs == 0xffffffff or (changed != attrs and not set_attributes(path, changed)):
                raise OSError("Could not set file permissions", name)
        else:
            follow = not bool(flags & _SYMLINK_PERMS)
            if add or remove:
                previous = stat.S_IMODE(os.stat(path, follow_symlinks=follow).st_mode)
                bits = previous | bits if add else previous & ~bits
            os.chmod(path, bits, follow_symlinks=follow)

    def read_symlink(self, name):
        path = self._path(name)
        return os.readlink(path) if path is not None else ""

    def remove(self, name, *, recursive=False):
        if self.storage.storage_has_game_file(name):
            self.storage.storage_delete(name)
            return 1
        path = self._path(name, writable=True)
        return _remove_path(path, recursive) if path is not None else 0

    def rename(self, source, target):
        self._check_name(source)
        self._check_name(target)
        if self.storage.storage_has_game_file(source):
            if self.storage.host_storage_unavailable(target):
                return
            if self.storage.storage_move_game_file(source, target, replace=True):
                return
            raise FileNotFoundError(source)
        self.pair(source, target, os.replace, writes_source=True)

    def resize(self, name, size):
        self._check_name(name)
        size = to_int(size)
        if size < 0:
            raise ValueError("File size cannot be negative")
        if self.storage.storage_has_game_file(name):
            with self.storage.storage_update(name, 0) as stream:
                stream.truncate(size)
            return
        path = self._path(name, writable=True)
        if path is not None:
            os.truncate(path, size)

    def disk_space(self, name):
        path = self._path(name)
        if path is None:
            return 0, 0, 0
        # Windows' free bytes available to this user can differ from the disk total.
        if self.storage.supports_windows_host():
            from .legacy_windows_files import disk_space
            return disk_space(os.path.abspath(path))
        if hasattr(os, "statvfs"):
            info = os.statvfs(path)
            return tuple(value * info.f_frsize for value in (info.f_blocks, info.f_bfree, info.f_bavail))
        result = shutil.disk_usage(path)
        return result.total, result.free, result.free

    def enumerate(self, name, order=None, recurse=False, depth=-1, follow=False):
        path = self._path(name)
        max_depth = to_int(depth)
        if not -(1 << 31) <= max_depth < 1 << 31:
            raise OverflowError("Directory depth out of range")
        if order is not None and not isinstance(order, str):
            return None
        if path is None:
            return TjsArray()
        descend, follow_links = to_bool(recurse), to_bool(follow)
        entries = []

        def visit(directory, level, ancestors):
            info = os.stat(directory)
            key = info.st_dev, info.st_ino
            if key in ancestors:
                return
            ancestors = ancestors | {key}
            with os.scandir(directory) as iterator:
                children = list(iterator)
            for entry in children:
                entries.append(entry.path)
                if (descend and (max_depth < 0 or level < max_depth)
                        and (follow_links or not os.path.isjunction(entry.path))
                        and entry.is_dir(follow_symlinks=follow_links)):
                    visit(entry.path, level + 1, ancestors)

        visit(path, 0, set())
        if order in ("+", "a", "-", "z", "ia", "iz"):
            entries.sort(key=lambda item: utf16_units(item.lower() if order[0] == "i" else item),
                         reverse=order in ("-", "z", "iz"))
        return TjsArray(entries)


def install(context):
    fs = _LocalFiles(context)
    tjs = context.tjs
    context.export("LocalFiles", NativeClass("LocalFiles", strict_member_reads=True))

    def method(name, action, minimum=1, paths=1, limit=None, *, strict_integer=False):
        def invoke(this, args):
            if len(args) < minimum:
                raise TjsRuntimeError(f"LocalFiles.{name}: bad parameter count")
            if any(not isinstance(value, str) for value in args[:paths]):
                raise TjsRuntimeError(f"LocalFiles.{name}: string argument required")
            if strict_integer and not isinstance(args[0], int):
                raise TjsRuntimeError(f"LocalFiles.{name}: integer argument required")
            values = [value.split("\0", 1)[0] if isinstance(value, str) and index < paths else value
                      for index, value in enumerate(args[:limit if limit is not None else minimum])]
            try:
                return action(*values)
            except (OSError, ValueError, OverflowError, NotImplementedError) as error:
                raise TjsRuntimeError(f"LocalFiles.{name}: {error}") from error
        context.method("LocalFiles." + name, invoke)

    for index, name in enumerate(_TYPE_NAMES):
        context.property("LocalFiles.ftf" + name, lambda _this, _args, quantity=index: quantity, static=True)
    for name, value in _PERMISSIONS.items():
        context.property("LocalFiles.pf" + name, lambda _this, _args, quantity=value: quantity, static=True)
    method("finalize", lambda: None, minimum=0, paths=0)
    for name, action in (("copy", _copy_path), ("copyDirectory", _copy_directory),
                         ("copyFile", _copy_file), ("copySymlink", _copy_symlink)):
        method(name, lambda src, dst, op=action: fs.copy(src, dst, op), 2, 2)
    method("createDirectory", fs.create_directory)
    method("createDirectories", lambda name: fs.create_directory(name, parents=True))
    for name, action in (
        ("createSymlink", os.symlink),
        ("createDirectorySymlink", lambda src, dst: os.symlink(src, dst, target_is_directory=True)),
        ("createHardLink", os.link),
    ):
        method(name, lambda src, dst, op=action: fs.pair(src, dst, op), 2, 2)
    method("exists", lambda name: int(fs.file_status(name)[0] > _MISSING))
    method("equivalent", fs.equivalent, 2, 2)
    method("fileSize", fs.file_size)
    method("hardLinkCount", lambda name: fs.stat_field(name, "links"))
    method("isEmpty", lambda name: fs.file_size(name, empty=True))
    for name, kind in (("isDirectory", _DIRECTORY), ("isRegularFile", _REGULAR), ("isSymlink", _SYMLINK)):
        method(name, lambda name, kind=kind: int(fs.file_status(name, follow=kind != _SYMLINK)[0] == kind))
    method("isOther", lambda name: int(fs.file_status(name)[0] > _SYMLINK))
    method("getLastWriteTime", lambda name: fs.stat_field(name, "mtime"))
    method("setLastWriteTime", fs.set_timestamp, 2)
    method("permissions", fs.permissions, 2)
    method("readSymlink", fs.read_symlink)
    method("remove", fs.remove)
    method("removeAll", lambda name: fs.remove(name, recursive=True))
    method("rename", fs.rename, 2, 2)
    method("resizeFile", fs.resize, 2)
    method("space", lambda name: _dictionary(tjs, **dict(zip(("capacity", "free", "available"), fs.disk_space(name)))))
    for index, name in enumerate(("spaceCapacity", "spaceFree", "spaceAvailable")):
        method(name, lambda name, index=index: fs.disk_space(name)[index])
    for name, follow in (("status", True), ("symlinkStatus", False)):
        method(name, lambda name, follow=follow: _dictionary(
            tjs, **dict(zip(("type", "permissions"), fs.file_status(name, follow=follow)))))
        method(name + "Type", lambda name, follow=follow: fs.file_status(name, follow=follow)[0])
        method(name + "Permissions", lambda name, follow=follow: fs.file_status(name, follow=follow)[1])
    # Boost 1.59's status_known(file_status(type)) also requires permission bits.
    method("statusKnown", lambda value: 0, paths=0, strict_integer=True)
    context.property("LocalFiles.currentPath", lambda _this, _args: (
        fs.storage.get_host_working_directory() if fs.storage.supports_desktop_host() else ""), static=True)
    context.property("LocalFiles.tempDirectoryPath", lambda _this, _args: (
        tempfile.gettempdir() if fs.storage.supports_desktop_host() else ""), static=True)
    method("uniquePath", _unique_path, minimum=0, limit=1)
    method("enumDirectoryEntry", fs.enumerate, limit=5)

    product = _dictionary(tjs, version=300000, debug=0, date="Sep  8 2015", time="16:11:44",
                          product="KTL.LocalFiles version:0.3.0.0 mode:Release")
    products = tjs.get_global("ktlDLL")
    if isinstance(products, TjsObject):
        tjs.set_member(products, "local_files", product)
    else:
        context.export("ktlDLL", _dictionary(tjs, local_files=product))


PLUGINS = (PythonPlugin("ktl_local_files.dll", install, smart_cache=False),)
