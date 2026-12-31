"""Versioned access to stock Ren’Py image sources."""

import os
import unicodedata
import zipfile
from dataclasses import dataclass


@dataclass(frozen=True)
class ImageSource:
    path: str
    stamp: tuple
    size: int
    offset: int = 0

    def read(self):
        steps = self.read_steps(max(1, self.size))
        return b"".join(steps)

    def read_steps(self, chunk_size):
        if self.offset < 0 or self.size < 0 or chunk_size <= 0:
            raise ValueError("Invalid image source range")
        with open(self.path, "rb") as stream:
            if _stat_stamp(os.fstat(stream.fileno())) != self.stamp:
                raise ValueError("Image source was replaced")
            stream.seek(self.offset)
            remaining = self.size
            while remaining:
                size = min(remaining, chunk_size)
                data = stream.read(size)
                if len(data) != size:
                    raise ValueError("Image source changed while reading")
                yield data
                remaining -= size
            if _stat_stamp(os.fstat(stream.fileno())) != self.stamp:
                raise ValueError("Image source changed while reading")

@dataclass(frozen=True)
class PackedImageSource:
    path: str
    stamp: tuple
    size: int
    parts: tuple = ()
    archive: zipfile.ZipFile | None = None
    member: zipfile.ZipInfo | None = None

    def read(self):
        return b"".join(self.read_steps(max(1, self.size)))

    def read_steps(self, chunk_size):
        if self.size < 0 or chunk_size <= 0:
            raise ValueError("Invalid image package range")
        with open(self.path, "rb") as stream:
            if _stat_stamp(os.fstat(stream.fileno())) != self.stamp:
                raise ValueError("Image package was replaced")
            if self.member is not None:
                if _stat_stamp(os.fstat(self.archive.fp.fileno())) != self.stamp:
                    raise ValueError("Open APK no longer matches its path")
                with self.archive.open(self.member) as data:
                    yield from _read_chunks(data, self.size, chunk_size)
            else:
                for part in self.parts:
                    if isinstance(part, bytes):
                        for offset in range(0, len(part), chunk_size):
                            yield part[offset:offset + chunk_size]
                    else:
                        offset, size = part
                        stream.seek(offset)
                        yield from _read_chunks(stream, size, chunk_size)
            if _stat_stamp(os.fstat(stream.fileno())) != self.stamp:
                raise ValueError("Image package changed while reading")


@dataclass(frozen=True)
class NativeImageSource:
    identity: tuple
    width: int | None = None
    height: int | None = None
    packed: ImageSource | PackedImageSource | None = None


def _read_chunks(stream, size, chunk_size):
    while size:
        count = min(size, chunk_size)
        data = stream.read(count)
        if len(data) != count:
            raise ValueError("Incomplete image package range")
        yield data
        size -= count


def _stat_stamp(stat):
    # Windows stat and fstat can report different ctime values for the same file.
    file_time = getattr(stat, "st_birthtime_ns", stat.st_ctime_ns) if os.name == "nt" else stat.st_ctime_ns
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, file_time


def _archive_container(source):
    """Return the physical file and range for a regular or APK-contained RPA."""
    apk = getattr(source, "apk", None)
    if apk is None:
        return os.fspath(source), 0, None

    return apk.apk, source.base, source.length


def _stock_loader(renpy):
    loader = renpy.loader
    allowed = (loader.load_from_file_open_callback, loader.load_from_filesystem,
               loader.load_from_archive, loader.load_from_apk, loader.load_from_remote_file)
    order = [allowed.index(callback) if callback in allowed else -1 for callback in loader.file_open_callbacks]
    expected = [0, 1, 2] + ([3] if renpy.android else [])
    if order not in (expected, expected + [4]):
        return False
    for callback in (renpy.config.file_open_callback, renpy.config.loadable_callback):
        if callback is not None and not getattr(callback, "_rpkrkr_plain_asset_passthrough", False):
            return False
    return True


def _loose_image_metadata(loader, name):
    metadata = getattr(loader, "_transpath_stat", None)
    if callable(metadata):
        info = metadata(name)
        if info is not NotImplemented:
            return info
    path = loader.transpath(name)
    return (path, os.stat(path)) if path is not None else None


def image_source(renpy, filename, *, absent=None):
    """Resolve the same stock loose/RPA source as Image.load, without executing loaders."""
    if not filename.startswith("krkr/") or not _stock_loader(renpy):
        return None
    loader = renpy.loader
    paths = [prefix + filename for prefix in loader.get_prefixes(directory="images")]
    translated = [name for path in paths if (name := loader.get_translate_path(path)) is not None]
    for candidate in (*translated, *paths):
        name = loader.lower_map.get(unicodedata.normalize("NFC", candidate.lower()), candidate)
        # Ren'Py can substitute names on these paths. Remote loading is checked
        # after local, archive, and APK sources, matching the stock callback order.
        if name.lower() in renpy.config.renamed_files:
            return None
        if not renpy.config.force_archives:
            result = _loose_image_metadata(loader, name)
            if result is not None:
                path, info = result
                stamp = _stat_stamp(info)
                return ImageSource(path, stamp, stamp[2])
        for path, index in loader.archives:
            if name not in index:
                continue
            parts = index[name]
            if len(parts) != 1 or len(parts[0]) != 2:
                return None
            offset, size = parts[0]
            physical, base, archive_size = _archive_container(path)
            stamp = _stat_stamp(os.stat(physical))
            limit = stamp[2] if archive_size is None else archive_size
            if offset < 0 or size < 0 or offset + size > limit:
                return None
            return ImageSource(physical, stamp, size, base + offset)
        # An APK entry takes precedence over the next search prefix.
        for apk in loader.apks:
            apk_name = name if apk in loader.split_apks else "/".join("x-" + part for part in name.split("/"))
            if apk_name in apk.info:
                return None
        if name in loader.remote_files:
            return None
    return absent


def native_image_source(renpy, filename, *, file_limit=2 * 1024 * 1024):
    """Return a stable identity for stock resources the engine must load itself."""
    if not filename.startswith("krkr/") or not _stock_loader(renpy):
        return None
    loader = renpy.loader
    paths = [prefix + filename for prefix in loader.get_prefixes(directory="images")]
    translated = [name for path in paths if (name := loader.get_translate_path(path)) is not None]
    for candidate in (*translated, *paths):
        name = loader.lower_map.get(unicodedata.normalize("NFC", candidate.lower()), candidate)
        if name.lower() in renpy.config.renamed_files:
            return None
        if not renpy.config.force_archives:
            result = _loose_image_metadata(loader, name)
            if result is not None:
                path, info = result
                stamp = _stat_stamp(info)
                return NativeImageSource(("filesystem", os.path.realpath(path), stamp))
        for path, index in loader.archives:
            if name in index:
                parts = index[name]
                if not isinstance(parts, (tuple, list)) or not 0 < len(parts) <= 32:
                    return None
                physical, base, archive_size = _archive_container(path)
                stamp = _stat_stamp(os.stat(physical))
                limit = stamp[2] if archive_size is None else archive_size
                size = 0
                ranges = []
                for part in parts:
                    if not isinstance(part, (tuple, list)):
                        return None
                    if len(part) == 1 and isinstance(part[0], bytes):
                        count = len(part[0])
                        ranges.append(part[0])
                    elif (len(part) == 2 and type(part[0]) is int and type(part[1]) is int
                          and part[0] >= 0 and part[1] >= 0 and sum(part) <= limit):
                        count = part[1]
                        ranges.append((base + part[0], part[1]))
                    else:
                        return None
                    size += count
                    if size > file_limit:
                        return None
                physical = os.path.realpath(physical)
                source = PackedImageSource(physical, stamp, size, tuple(ranges))
                return NativeImageSource(("archive", physical, stamp, base, archive_size), packed=source)
        if renpy.android:
            for apk in loader.apks:
                apk_name = name if apk in loader.split_apks else "/".join("x-" + part for part in name.split("/"))
                if apk_name in apk.info:
                    info = apk.info[apk_name]
                    size = getattr(info, "file_size", None)
                    if (type(size) is not int or not 0 < size <= file_limit
                            or not 0 < info.compress_size <= file_limit):
                        return None
                    physical = os.path.realpath(apk.apk)
                    stamp = _stat_stamp(os.stat(physical))
                    offset = apk.offset.get(apk_name)
                    if (info.compress_type == zipfile.ZIP_STORED and type(offset) is int
                            and 0 <= offset <= stamp[2] - size):
                        source = ImageSource(physical, stamp, size, offset)
                    else:
                        source = PackedImageSource(physical, stamp, size, archive=apk.zf, member=info)
                    return NativeImageSource(("apk", id(apk), apk_name, stamp), packed=source)
        if name in loader.remote_files and renpy.emscripten:
            metadata = loader.remote_files[name]
            width = height = None
            if isinstance(metadata, dict) and metadata.get("type") == "image":
                dimensions = metadata.get("size")
                if (isinstance(dimensions, (tuple, list)) and len(dimensions) == 2
                        and all(type(value) is int and value > 0 for value in dimensions)):
                    width, height = dimensions
            return NativeImageSource(("remote", name, repr(metadata)), width, height)
    return None
