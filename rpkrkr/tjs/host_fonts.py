"""Read installed font families and expose selected faces to the text renderer."""

import os
import posixpath
import sys
from dataclasses import dataclass
from functools import cached_property
from hashlib import sha256
from struct import error as StructError, unpack, unpack_from
from unicodedata import normalize

from .font_metrics import _resource_font_fields, font_table_info


FONT_SUFFIXES = (".ttf", ".otf", ".ttc", ".otc")
_VIRTUAL_PREFIX = "_rpkrkr_host_fonts/"


def font_key(name):
    return normalize("NFC", name.strip()).casefold()


def _directory_fonts(roots):
    for root in roots:
        for directory, _, files in os.walk(root):
            for name in files:
                if name.lower().endswith(FONT_SUFFIXES):
                    yield os.path.join(directory, name)


def _linux_fonts():
    import subprocess

    try:
        files = subprocess.check_output(["fc-list", "-f", "%{file}\n"],
                                        stderr=subprocess.DEVNULL, timeout=3)
    except (OSError, subprocess.SubprocessError):
        files = b""
    if files.strip():
        return tuple(os.fsdecode(path) for path in files.splitlines() if posixpath.isabs(path))
    home = os.path.expanduser("~")
    data_home = os.getenv("XDG_DATA_HOME") or posixpath.join(home, ".local", "share")
    data_dirs = (os.getenv("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":")
    return _directory_fonts([posixpath.join(root, "fonts") for root in (data_home, *data_dirs)
                             if posixpath.isabs(root)] + [posixpath.join(home, ".fonts")])


def _bind(lib, name, result, *args):
    function = getattr(lib, name)
    function.restype, function.argtypes = result, args
    return function


def _android_fonts():
    """Use the NDK system font iterator when its symbols are available."""
    import ctypes as ct

    lib = ct.CDLL("libandroid.so")
    ptr = ct.c_void_p
    new = _bind(lib, "ASystemFontIterator_open", ptr)
    next_font = _bind(lib, "ASystemFontIterator_next", ptr, ptr)
    close = _bind(lib, "ASystemFontIterator_close", None, ptr)
    path = _bind(lib, "AFont_getFontFilePath", ct.c_char_p, ptr)
    release = _bind(lib, "AFont_close", None, ptr)
    iterator = new()
    if not iterator:
        return
    try:
        while font := next_font(iterator):
            try:
                if value := path(font):
                    yield os.fsdecode(value)
            finally:
                release(font)
    finally:
        close(iterator)


def _apple_fonts():
    """Get file URLs for font descriptors visible to the current application."""
    import ctypes as ct

    framework = "/System/Library/Frameworks/{0}.framework/{0}"
    core = ct.CDLL(framework.format("CoreText"))
    cf = ct.CDLL(framework.format("CoreFoundation"))
    ptr = ct.c_void_p
    create = _bind(core, "CTFontCollectionCreateFromAvailableFonts", ptr, ptr)
    descriptors = _bind(core, "CTFontCollectionCreateMatchingFontDescriptors", ptr, ptr)
    attribute = _bind(core, "CTFontDescriptorCopyAttribute", ptr, ptr, ptr)
    url_key = ptr.in_dll(core, "kCTFontURLAttribute")
    length = _bind(cf, "CFArrayGetCount", ct.c_long, ptr)
    item = _bind(cf, "CFArrayGetValueAtIndex", ptr, ptr, ct.c_long)
    release = _bind(cf, "CFRelease", None, ptr)
    type_id = _bind(cf, "CFGetTypeID", ct.c_ulong, ptr)
    url_type = _bind(cf, "CFURLGetTypeID", ct.c_ulong)()
    to_path = _bind(cf, "CFURLGetFileSystemRepresentation", ct.c_ubyte,
                    ptr, ct.c_ubyte, ct.c_void_p, ct.c_long)

    collection = create(None)
    if not collection:
        return
    try:
        matches = descriptors(collection)
        if not matches:
            return
        try:
            buffer = ct.create_string_buffer(4096)
            for index in range(length(matches)):
                url = attribute(item(matches, index), url_key)
                if not url:
                    continue
                try:
                    if type_id(url) == url_type and to_path(url, 1, buffer, len(buffer)):
                        yield os.fsdecode(buffer.value)
                finally:
                    release(url)
        finally:
            release(matches)
    finally:
        release(collection)


def host_font_files(platform):
    """Use only the current platform's font APIs and standard font directories."""
    if platform == "Linux" and sys.platform.startswith("linux"):
        yield from _linux_fonts()
    elif platform == "Android" and sys.platform in ("android", "linux"):
        try:
            paths = tuple(_android_fonts())
        except (ImportError, AttributeError, OSError):
            paths = ()
        yield from paths
        yield from _directory_fonts(("/system/fonts", "/product/fonts", "/system_ext/fonts",
                                     "/vendor/fonts", "/odm/fonts"))
    elif ((platform == "macOS" and sys.platform == "darwin") or
          (platform == "iOS" and sys.platform in ("ios", "darwin"))):
        try:
            yield from _apple_fonts()
        except (ImportError, AttributeError, OSError, ValueError):
            pass
        roots = ["/System/Library/Fonts"]
        if platform == "macOS":
            roots.extend(("/Library/Fonts", os.path.expanduser("~/Library/Fonts")))
        yield from _directory_fonts(roots)


def _family_names(field):
    data = field(b"name", 0, 6)
    if len(data) != 6:
        return ()
    _, count, start = unpack(">HHH", data)
    table = field(b"name", 6, count * 12)
    records = []
    for offset in range(0, len(table) - 11, 12):
        platform, _, language, name_id, length, pos = unpack_from(">6H", table, offset)
        if name_id not in (1, 16) or platform not in (0, 1, 3) or not 0 < length <= 1024:
            continue
        try:
            name = field(b"name", start + pos, length).decode("mac_roman" if platform == 1 else "utf-16-be")
        except UnicodeError:
            continue
        name = name.strip()
        if name and all(ord(char) >= 32 for char in name):
            # Prefer typographic family names, with English as a stable display name.
            records.append((name_id != 16, language not in (0x409, 0), platform == 1, name))
    return tuple(dict.fromkeys(record[3] for record in sorted(records)))


@dataclass(frozen=True)
class HostFace:
    path: str
    index: int
    info: tuple
    names: tuple
    style_rank: tuple

    @cached_property
    def loader_key(self):
        suffix = os.path.splitext(self.path)[1].lower()
        return _VIRTUAL_PREFIX + sha256(os.fsencode(self.path)).hexdigest() + suffix


def _font_faces(path):
    with open(path, "rb") as stream:
        header = stream.read(12)
        if len(header) < 12:
            return
        count = unpack_from(">I", header, 8)[0] if header.startswith(b"ttcf") else 1
        if not 0 < count <= 4096:
            return
        for index in range(count):
            try:
                stream.seek(0)
                tables, field = _resource_font_fields(stream, index)
                if not {b"head", b"cmap"} <= tables.keys() or not tables.keys() & {b"glyf", b"CFF ", b"CFF2"}:
                    continue
                names = _family_names(field)
                if not names:
                    continue
                weight = int.from_bytes(field(b"OS/2", 4, 2), "big") or 400
                selection = int.from_bytes(field(b"OS/2", 62, 2), "big")
                style = (bool(selection & 0x201), abs(weight - 400))
                yield HostFace(path, index, font_table_info(tables, field), names, style)
            except (OSError, StructError, ValueError):
                continue


class HostFonts:
    """A read-only catalog, discovered on demand and kept in memory for the session."""

    def __init__(self, platform):
        self.platform = platform
        self._virtual_paths = {}
        self._loader_config = None

    @cached_property
    def _catalog(self):
        paths = set()
        for path in host_font_files(self.platform):
            if os.path.isabs(path) and path.lower().endswith(FONT_SUFFIXES):
                paths.add(os.path.realpath(path))
        families, aliases = {}, {}
        for path in sorted(paths):
            try:
                for face in _font_faces(path):
                    key = font_key(face.names[0])
                    if key not in families or face.style_rank < families[key].style_rank:
                        families[key] = face
                    for name in face.names:
                        aliases.setdefault(font_key(name), key)
            except OSError:
                continue
        return families, aliases

    def names(self):
        return tuple(face.names[0] for face in self._catalog[0].values())

    def lookup(self, name):
        families, aliases = self._catalog
        key = font_key(name)
        return families.get(key) or families.get(aliases.get(key))

    def render_path(self, face, config):
        key = face.loader_key
        self._virtual_paths[key] = face.path
        if self._loader_config is not config:
            self._install_reader(config)
        return f"{face.index}@{key}" if face.index else key

    def _install_reader(self, config):
        previous = getattr(config, "file_open_callback", None)
        paths = getattr(previous, "_rpkrkr_host_font_paths", None)
        if isinstance(paths, dict):
            paths.update(self._virtual_paths)
            self._virtual_paths = paths
            self._loader_config = config
            return
        paths = self._virtual_paths
        try:
            from renpy.pygame.iostream import IOPath as open_font
        except ImportError:
            open_font = open

        def read_font(name):
            path = paths.get(name)
            if path is not None:
                try:
                    return open_font(path, "rb")
                except OSError:
                    return None
            return previous(name) if previous is not None else None

        read_font._rpkrkr_plain_asset_passthrough = (
            previous is None or getattr(previous, "_rpkrkr_plain_asset_passthrough", False))
        read_font._rpkrkr_game_file_reader = getattr(previous, "_rpkrkr_game_file_reader", False)
        read_font._rpkrkr_video_urls = getattr(previous, "_rpkrkr_video_urls", {})
        read_font._rpkrkr_plugin_storage = getattr(previous, "_rpkrkr_plugin_storage", None)
        read_font._rpkrkr_host_font_paths = paths
        config.file_open_callback = read_font
        self._loader_config = config
