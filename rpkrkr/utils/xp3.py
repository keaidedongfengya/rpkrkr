# -*- coding: utf-8 -*-
"""Read and extract standard unencrypted KiriKiri XP3 archives.

The reader supports standalone archives and archives embedded in EXEs,
zlib-compressed segments, and supported entry compression wrappers.
"""

import ntpath
import os
import posixpath
import re
import struct
import string
import zlib
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path, PureWindowsPath
from typing import Callable, List, Optional, Tuple

__all__ = [
    "Xp3Error",
    "Xp3Segment",
    "Xp3Entry",
    "Xp3Archive",
    "NoCrypt",
    "normalize_archive_name",
    "lz4_block_decompress",
    "lz4_frame_decompress",
]


# ============================================================================
# Archive constants.
# ============================================================================

XP3_HEADER = b"XP3\r\n \n\x1a\x8b\x67\x01"

COPY_BUFFER_SIZE = 64 * 1024

# Entry chunk identifiers.
SIG_FILE = 0x656C6946  # 'File'
SIG_INFO = 0x6F666E69  # 'info'
SIG_SEGM = 0x6D676573  # 'segm'
SIG_ADLR = 0x726C6461  # 'adlr'

# Entry compression signatures.
SIG_LZ4 = 0x184D2204
SIG_MDF = 0x66646D


class Xp3Error(Exception):
    """Error raised while reading or extracting an XP3 archive."""


_ARCHIVE_NAME_TRANSLATION = str.maketrans(string.ascii_uppercase + "\\", string.ascii_lowercase + "/")
_INVALID_PATH_CHAR = re.compile(r'[<>:"|?*\x00-\x1f]')
_is_reserved = getattr(ntpath, "isreserved", lambda name: PureWindowsPath(name).is_reserved())


def normalize_archive_name(name: str) -> str:
    """Normalize a KiriKiri archive storage name, folding ASCII case only."""
    name = name.partition("\0")[0].translate(_ARCHIVE_NAME_TRANSLATION)
    return re.sub(r"/+", "/", name).lstrip("/")


def loose_entry_path(name: str) -> str:
    """Validate a name before publishing it as a cross-platform loose file."""
    name = name.replace("\\", "/")
    if any(0xD800 <= ord(ch) <= 0xDFFF for ch in name):
        raise Xp3Error("XP3 条目名含有无法跨平台落盘的 UTF-16 代理码元: %s" % ascii(name))
    path = posixpath.normpath(name)
    if (path == "." or path.startswith("/") or name.endswith("/")
            or ".." in name.split("/") or _INVALID_PATH_CHAR.search(name)
            or any(part.endswith((" ", ".")) or _is_reserved(part) for part in path.split("/"))):
        raise Xp3Error("非法条目路径: %r" % name)
    return path


# ============================================================================
# Little-endian byte cursor.
# ============================================================================


class ByteStream:
    """Read little-endian values from memory. Fixed-width reads raise EOFError on truncation."""

    __slots__ = ("_data", "_pos")

    def __init__(self, data: bytes = b"", endian: str = "<"):
        self._data = bytes(data)
        self._pos = 0


    def read(self, n: int = -1) -> bytes:
        if n < 0:
            n = len(self._data) - self._pos
        n = min(n, len(self._data) - self._pos)
        r = self._data[self._pos:self._pos + n]
        self._pos += n
        return r

    def read_byte(self) -> int:
        """Read one byte and return -1 at end of input."""
        if self._pos >= len(self._data):
            return -1
        b = self._data[self._pos]
        self._pos += 1
        return b

    def peek_byte(self) -> int:
        """Peek at one byte and return -1 at end of input."""
        if self._pos >= len(self._data):
            return -1
        return self._data[self._pos]

    def seek(self, pos: int) -> None:
        self._pos = max(0, int(pos))

    def tell(self) -> int:
        return self._pos

    def skip(self, n: int) -> None:
        self._pos += int(n)

    def remaining(self) -> int:
        return len(self._data) - self._pos

    def getvalue(self) -> bytes:
        return self._data

    # Fixed-width integers.

    def _unpack(self, fmt: str, size: int):
        if self._pos + size > len(self._data):
            raise EOFError("ByteStream: 读取越界")
        v = struct.unpack_from(fmt, self._data, self._pos)[0]
        self._pos += size
        return v

    def read_uint8(self) -> int:
        return self._unpack("<B", 1)

    def read_int8(self) -> int:
        return self._unpack("<b", 1)

    def read_uint16(self) -> int:
        return self._unpack("<H", 2)

    def read_int16(self) -> int:
        return self._unpack("<h", 2)

    def read_uint32(self) -> int:
        return self._unpack("<I", 4)

    def read_int32(self) -> int:
        return self._unpack("<i", 4)

    def read_uint64(self) -> int:
        return self._unpack("<Q", 8)

    def read_int64(self) -> int:
        return self._unpack("<q", 8)

    def read_chars(self, n: int) -> str:
        """Read n little-endian UTF-16 code units from the index."""
        if self._pos + n * 2 > len(self._data):
            raise EOFError("ByteStream: 读取字符串越界")
        raw = self._data[self._pos:self._pos + n * 2]
        self._pos += n * 2
        return raw.decode("utf-16-le", "surrogatepass")


# ============================================================================
# Read-only archive view.
# ============================================================================


class ArcView:
    """Expose a read-only view of archive bytes or a memory-mapped file."""

    __slots__ = ("data", "length", "max_offset", "path")

    def __init__(self, data, path: str = ""):
        self.data = data
        self.length = len(data)
        self.max_offset = len(data)
        self.path = path

    def read_uint8(self, off: int) -> int:
        if off + 1 > self.length:
            raise EOFError("ArcView: 越界")
        return self.data[off]

    def read_uint16(self, off: int) -> int:
        if off + 2 > self.length:
            raise EOFError("ArcView: 越界")
        return struct.unpack_from("<H", self.data, off)[0]

    def read_uint32(self, off: int) -> int:
        if off + 4 > self.length:
            raise EOFError("ArcView: 越界")
        return struct.unpack_from("<I", self.data, off)[0]

    def read_int64(self, off: int) -> int:
        if off + 8 > self.length:
            raise EOFError("ArcView: 越界")
        return struct.unpack_from("<q", self.data, off)[0]

    def read_bytes(self, off: int, size: int) -> bytes:
        if off < 0 or off + size > self.length:
            raise EOFError("ArcView: 读取范围越界")
        return bytes(self.data[off:off + size])

    def bytes_equal(self, off: int, sig: bytes) -> bool:
        if off < 0 or off + len(sig) > self.length:
            return False
        return self.data[off:off + len(sig)] == sig

    def create_stream(self, off: int, size: int) -> ByteStream:
        return ByteStream(self.read_bytes(off, size))

    def find(self, needle: bytes, start: int = 0) -> int:
        return self.data.find(needle, start)


# ============================================================================
# Archive records.
# ============================================================================


@dataclass
class Xp3Segment:
    is_compressed: bool = False
    offset: int = 0          # Absolute archive offset.
    size: int = 0            # Uncompressed size.
    packed_size: int = 0     # Compressed size.


@dataclass
class Xp3Entry:
    name: str = ""
    size: int = 0            # Uncompressed size.
    packed_size: int = 0     # Compressed size.
    offset: int = 0
    is_packed: bool = False
    is_encrypted: bool = False
    hash: int = 0
    type: str = ""
    segments: List[Xp3Segment] = field(default_factory=list)

    @property
    def path(self) -> str:
        return normalize_archive_name(self.name)

    @property
    def ext(self) -> str:
        i = self.name.rfind(".")
        return self.name[i + 1:].lower() if i >= 0 else ""


# ============================================================================
# LZ4 decompression.
# ============================================================================


def lz4_block_decompress(src: bytes) -> bytes:
    """Decode one LZ4 block, with a Python fallback when native code is unavailable."""
    if type(src) is bytes:
        from . import _xp3_native

        decode = _xp3_native.load()
        if decode is not None:
            result = decode(src)
            if result is not None:
                return result
    # Keep the existing detailed errors for invalid input.
    return _lz4_block_decompress_python(src)


def _lz4_block_decompress_python(src: bytes) -> bytes:
    """Decode a standard LZ4 block of literal and match sequences."""
    out = bytearray()
    i = 0
    n = len(src)

    while i < n:
        token = src[i]
        i += 1

        # Read the literal length.
        lit_len = token >> 4
        if lit_len == 15:
            while True:
                if i >= n:
                    raise Xp3Error("LZ4: literal 长度扩展越界")
                b = src[i]
                i += 1
                lit_len += b
                if b != 255:
                    break

        if i + lit_len > n:
            raise Xp3Error("LZ4: literal 数据越界")
        out += src[i:i + lit_len]
        i += lit_len

        # The final literal run has no following match.
        if i >= n:
            break

        if i + 2 > n:
            raise Xp3Error("LZ4: offset 越界")
        offset = src[i] | (src[i + 1] << 8)
        i += 2
        if offset == 0:
            raise Xp3Error("LZ4: offset 为 0")

        match_len = token & 0x0F
        if match_len == 15:
            while True:
                if i >= n:
                    raise Xp3Error("LZ4: match 长度扩展越界")
                b = src[i]
                i += 1
                match_len += b
                if b != 255:
                    break
        match_len += 4

        start = len(out) - offset
        if start < 0:
            raise Xp3Error("LZ4: match 引用早于输出开头")

        # Copy in order because the match can overlap the bytes just written.
        for k in range(match_len):
            out.append(out[start + k])

    return bytes(out)


def lz4_frame_decompress(data: bytes) -> bytes:
    """Decode a standard LZ4 frame, including its frame signature."""
    return _lz4_frame_decompress(data, lz4_block_decompress)


def _lz4_frame_decompress(data, decode_block):
    n = len(data)
    if n < 7:
        raise Xp3Error("LZ4 frame: 数据太短")

    magic = struct.unpack_from("<I", data, 0)[0]
    if magic != SIG_LZ4:
        raise Xp3Error("LZ4 frame: magic 不匹配")

    p = 4
    flg = data[p]
    p += 1
    bd = data[p]
    p += 1
    _ = bd  # The descriptor's block size limit does not affect this decoder.

    has_content_size = bool(flg & 0x08)
    has_dict_id = bool(flg & 0x01)
    has_block_checksum = bool(flg & 0x10)
    has_content_checksum = bool(flg & 0x04)

    if has_content_size:
        if p + 8 > n:
            raise Xp3Error("LZ4 frame: content size 越界")
        p += 8
    if has_dict_id:
        if p + 4 > n:
            raise Xp3Error("LZ4 frame: dict id 越界")
        p += 4
    # HC
    p += 1

    out = []

    while True:
        if p + 4 > n:
            raise Xp3Error("LZ4 frame: block size 越界")
        block_size = struct.unpack_from("<I", data, p)[0]
        p += 4

        if block_size == 0:
            break

        uncompressed = bool(block_size & 0x80000000)
        block_size &= 0x7FFFFFFF

        if p + block_size > n:
            raise Xp3Error("LZ4 frame: block 数据越界")
        block = data[p:p + block_size]
        p += block_size

        if uncompressed:
            out.append(block)
        else:
            out.append(decode_block(block))

        if has_block_checksum:
            p += 4

    if has_content_checksum:
        p += 4

    return b"".join(out)


# ============================================================================
# Entry name table.
# ============================================================================


class FilenameMap:
    """Resolve entries whose names are stored separately from their index records."""

    __slots__ = ("_map", "_shortcuts")

    def __init__(self):
        self._map = {}
        self._shortcuts = {}

    def add(self, hash_val: int, name: str) -> None:
        if hash_val and name:
            self._map[hash_val] = name

    def add_shortcut(self, key: str, name: str) -> None:
        self._shortcuts[key] = name

    def get(self, hash_val: int, default: str = "") -> str:
        return self._map.get(hash_val, default)

    @property
    def count(self) -> int:
        return len(self._map)


# ============================================================================
# Entry compression wrappers for unencrypted archives.
# ============================================================================


class NoCrypt:
    """Unwrap supported entry compression for unencrypted archives."""

    def entry_read_filter_stream(self, entry: Xp3Entry, src, dst, size: int) -> int:
        data = self.filter_entry(entry, src.read())
        dst.write(data)
        return len(data)

    @staticmethod
    def filter_entry(entry: Xp3Entry, data: bytes) -> bytes:
        if entry.size <= 5 or entry.type == "audio" or len(data) < 5:
            return data

        signature = struct.unpack_from("<I", data, 0)[0]

        if signature == SIG_LZ4:
            if entry.is_encrypted:
                return _lz4_frame_decompress(data, _lz4_block_decompress_python)
            return lz4_frame_decompress(data)
        if signature == SIG_MDF:
            return NoCrypt._decompress_mdf(entry, data)
        return data

    @staticmethod
    def _decompress_mdf(entry: Xp3Entry, data: bytes) -> bytes:
        """Inflate the zlib stream after the mdf header."""
        if len(data) < 8:
            return data

        entry.size = struct.unpack_from("<I", data, 4)[0]
        entry.is_packed = True

        try:
            with memoryview(data)[8:] as body:
                return zlib.decompress(body)
        except Exception:
            return data


# ============================================================================
# XP3 index parsing.
# ============================================================================


class Xp3Opener:
    TAG = "XP3"

    def __init__(self):
        self.forced_cipher = None

    def try_open(self, view: ArcView) -> Optional[Tuple[List[Xp3Entry], NoCrypt]]:
        if view.bytes_equal(0, XP3_HEADER):
            return self._try_open_at(view, 0)
        if not view.bytes_equal(0, b"MZ"):
            return None

        # The executable may itself contain a copy of the magic constant.
        # Continue past it until the bytes point to a valid XP3 index.
        empty = None
        last_error = None
        start = 2
        while (offset := view.find(XP3_HEADER, start)) >= 0:
            start = offset + len(XP3_HEADER)
            try:
                archive = self._try_open_at(view, offset)
            except (EOFError, Xp3Error) as error:
                last_error = error
                continue
            if archive is not None:
                if archive[0]:
                    return archive
                empty = archive
        if empty is None and last_error is not None:
            raise last_error
        return empty

    def _try_open_at(self, view: ArcView, base_offset: int) -> Optional[Tuple[List[Xp3Entry], NoCrypt]]:
        dir_offset = base_offset + view.read_int64(base_offset + 0x0B)
        minimum = base_offset + 0x13
        if not minimum <= dir_offset < view.max_offset:
            return None

        # Follow the compressed index pointer.
        if view.read_uint32(dir_offset) == 0x80:
            dir_offset = base_offset + view.read_int64(dir_offset + 9)
            if not minimum <= dir_offset < view.max_offset:
                return None

        header_type = view.read_uint8(dir_offset)
        if header_type not in (0, 1):
            return None

        if header_type == 0:
            header_size = view.read_int64(dir_offset + 1)
            if not 0 <= header_size <= 0xFFFFFFFF:
                return None
            header_stream = view.create_stream(dir_offset + 9, int(header_size))
        else:
            packed_size = view.read_int64(dir_offset + 1)
            if not 0 <= packed_size <= 0xFFFFFFFF:
                return None
            blob = view.read_bytes(dir_offset + 17, int(packed_size))
            try:
                header_stream = ByteStream(zlib.decompress(blob))
            except Exception:
                return None

        if header_stream is None:
            return None

        crypt = NoCrypt()
        # A zero-length index is a valid archive, including when compressed.
        # Keep rejecting nonempty indexes that yield no valid file records.
        if header_stream.peek_byte() == -1:
            if header_type == 1 and view.read_int64(dir_offset + 9) != 0:
                return None
            return [], crypt

        entries: List[Xp3Entry] = []
        filename_map = FilenameMap()
        header = ByteStream(header_stream.getvalue())
        cursor = 0

        while header.peek_byte() != -1:
            try:
                entry_signature = header.read_uint32()
                entry_size = header.read_int64()
                if entry_size < 0:
                    break

                cursor += 12 + entry_size

                if entry_signature == SIG_FILE:
                    entry = self._parse_file_entry(header, entry_size, base_offset, view, filename_map)
                    if entry and entry.name and entry.segments:
                        entries.append(entry)
                elif (entry_signature >> 24) == 0x3A:
                    # Read recognized name chunks using the shared entry layout.
                    self._parse_name_section(header, entry_size, base_offset, view, filename_map)
                elif entry_size > 7:
                    # Record a separately indexed name.
                    hash_val = header.read_uint32()
                    name_size = header.read_int16()
                    if name_size > 0:
                        entry_size -= 6
                        if name_size * 2 <= entry_size:
                            filename = header.read_chars(name_size)
                            filename_map.add(hash_val, filename)

                header.seek(cursor)
            except EOFError:
                break

        if not entries:
            return None

        # Resolve entries using the name table.
        for entry in entries:
            if not entry.name and entry.hash:
                entry.name = filename_map.get(entry.hash, entry.name)

        return entries, crypt

    # File entry parsing.

    def _parse_file_entry(self, header, entry_size, base_offset, view, filename_map):
        entry = Xp3Entry()
        start_pos = header.tell()

        while header.tell() - start_pos < entry_size:
            try:
                section = header.read_uint32()
                section_size = header.read_int64()

                if section_size > entry_size - (header.tell() - start_pos):
                    # The info chunk can consume the remainder of the entry.
                    if section != SIG_INFO:
                        break
                    section_size = entry_size - (header.tell() - start_pos)

                next_pos = header.tell() + section_size

                if section == SIG_INFO:
                    if entry.size != 0 or entry.name:
                        header.seek(next_pos)
                        continue

                    entry.is_encrypted = header.read_uint32() != 0
                    file_size = header.read_int64()
                    packed_size = header.read_int64()

                    if file_size >= 0xFFFFFFFF or packed_size > 0xFFFFFFFF:
                        header.seek(next_pos)
                        continue

                    entry.size = int(file_size)
                    entry.packed_size = int(packed_size)
                    entry.is_packed = file_size != packed_size

                    name_size = header.read_int16()
                    if name_size <= 0 or header.tell() + 2 * name_size > next_pos:
                        raise Xp3Error("XP3 info 段的 UTF-16LE 条目名称长度无效: %s" % view.path)
                    name_data = header.read_chars(name_size)

                    if not name_data:
                        header.seek(next_pos)
                        continue

                    if filename_map.count > 0:
                        entry.name = filename_map.get(entry.hash, name_data)
                    else:
                        entry.name = name_data

                elif section == SIG_SEGM:
                    segment_count = int(section_size // 0x1C)
                    for _ in range(segment_count):
                        compressed = header.read_int32() != 0
                        segment_offset = base_offset + header.read_int64()
                        segment_size = header.read_int64()
                        segment_packed_size = header.read_int64()
                        if segment_offset < view.max_offset:
                            entry.segments.append(Xp3Segment(
                                is_compressed=compressed,
                                offset=int(segment_offset),
                                size=int(segment_size),
                                packed_size=int(segment_packed_size),
                            ))
                    if entry.segments:
                        entry.offset = entry.segments[0].offset

                elif section == SIG_ADLR:
                    if section_size == 4:
                        entry.hash = header.read_uint32()

                header.seek(next_pos)
            except EOFError:
                break

        return entry

    # Standalone name chunks.

    def _parse_name_section(self, header, entry_size, base_offset, view, filename_map):
        if entry_size < 0x10:
            return

        offset = header.read_int64() + base_offset
        _unpacked_size = header.read_uint32()
        size = header.read_uint32()

        if offset <= 0 or offset + size > view.max_offset:
            return

        data = view.read_bytes(offset, size)

        try:
            decompressed = zlib.decompress(data)
        except Exception:
            decompressed = data

        sub = ByteStream(decompressed)
        cursor = 0

        while sub.peek_byte() != -1:
            try:
                _sig = sub.read_uint32()
                entry_sz = sub.read_int64()
                if entry_sz < 0:
                    break

                cursor += 12 + entry_sz

                hash_val = sub.read_uint32()
                name_size = sub.read_int16()
                if name_size > 0:
                    entry_sz -= 6
                    if name_size * 2 <= entry_sz:
                        filename = sub.read_chars(name_size)
                        filename_map.add(hash_val, filename)

                sub.seek(cursor)
            except EOFError:
                break

        filename_map.add_shortcut("$", "startup.tjs")

    # File data reads.

    def open_entry_stream(self, view: ArcView, entry: Xp3Entry) -> Tuple[BytesIO, int]:
        data = self.read_entry(view, entry)
        return BytesIO(data), len(data)

    def read_entry(self, view: ArcView, entry: Xp3Entry) -> bytes:
        if len(entry.segments) == 1 and not entry.is_encrypted:
            raw = self._read_segment(view, entry.segments[0])
        else:
            raw = self._read_entry_raw(view, entry)

        try:
            return NoCrypt.filter_entry(entry, raw)
        except Exception:
            return raw

    @staticmethod
    def _read_segment(view: ArcView, segment: Xp3Segment) -> bytes:
        size = segment.packed_size if segment.is_compressed else segment.size
        if not segment.is_compressed:
            return view.read_bytes(segment.offset, size)

        end = segment.offset + size
        if 0 <= segment.offset <= end <= view.length:
            try:
                with memoryview(view.data) as data, data[segment.offset:end] as packed:
                    return zlib.decompress(packed)
            except Exception:
                # Preserve the old fallback for data that fails zlib decoding.
                return view.read_bytes(segment.offset, size)

        # Use the legacy bounds and slice behavior outside the normal range.
        packed = view.read_bytes(segment.offset, size)
        try:
            return zlib.decompress(packed)
        except Exception:
            return packed

    @staticmethod
    def _read_entry_raw(view: ArcView, entry: Xp3Entry) -> bytes:
        """Join the entry's decompressed segments."""
        return b"".join(Xp3Opener._read_segment(view, segment) for segment in entry.segments)


# ============================================================================
# Public archive interface.
# ============================================================================


class Xp3Archive:
    """Read entries and extract files from a read-only XP3 archive."""

    def __init__(self, path: str, view: ArcView, opener: Xp3Opener,
                 entries: List[Xp3Entry], fileobj=None, mm=None):
        self.path = path
        self.view = view
        self.opener = opener
        self._entries = entries
        self._file = fileobj
        self._mm = mm
        self._by_name = {}
        for e in entries:
            self._by_name.setdefault(e.path, e)


    @classmethod
    def open(cls, path: str) -> "Xp3Archive":
        path = os.fspath(path)
        f = open(path, "rb")
        mm = None
        try:
            import mmap

            mm = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
            view = ArcView(mm, path=path)
        except Exception:
            data = f.read()
            f.close()
            f = None
            view = ArcView(data, path=path)

        opener = Xp3Opener()
        try:
            result = opener.try_open(view)
            if result is None:
                raise Xp3Error("不是有效的 XP3 封包（或使用了不支持的加密）: %s" % path)
        except BaseException:
            if mm is not None:
                mm.close()
            if f is not None:
                f.close()
            raise

        entries, _crypt = result
        return cls(path, view, opener, entries, f, mm)


    def entries(self) -> List[Xp3Entry]:
        return list(self._entries)

    def __len__(self) -> int:
        return len(self._entries)

    def find(self, name: str) -> Optional[Xp3Entry]:
        return self._by_name.get(normalize_archive_name(name))

    def glob(self, suffix: str) -> List[Xp3Entry]:
        suffix = normalize_archive_name(suffix)
        return [e for e in self._entries if e.path.endswith(suffix)]


    def read_entry(self, entry: Xp3Entry) -> bytes:
        return self.opener.read_entry(self.view, entry)

    def read(self, name: str) -> bytes:
        entry = self.find(name)
        if entry is None:
            raise KeyError("封包里没有这个文件: %s" % name)
        return self.read_entry(entry)


    def extract_all(self, dest: str, progress: Optional[Callable] = None,
                    overwrite: bool = True) -> List[str]:
        dest = os.path.abspath(os.fspath(dest))
        os.makedirs(dest, exist_ok=True)
        root = Path(dest).resolve()

        written = []
        total = len(self._entries)

        for i, entry in enumerate(self._entries):
            try:
                loose_entry_path(entry.name)
                rel = loose_entry_path(entry.path)
            except Xp3Error as error:
                raise Xp3Error("%s: %s" % (self.path, error)) from error
            target = os.path.join(dest, rel)
            if not Path(target).resolve().is_relative_to(root):
                raise Xp3Error("非法条目路径: %s" % rel)

            parent = os.path.dirname(target)
            if parent:
                os.makedirs(parent, exist_ok=True)

            if overwrite or not os.path.exists(target):
                data = self.read_entry(entry)
                with open(target, "wb") as fo:
                    fo.write(data)
                written.append(target)

            if progress is not None:
                progress(i + 1, total, entry)

        return written


    def close(self) -> None:
        if self._mm is not None:
            try:
                self._mm.close()
            except Exception:
                pass
            self._mm = None
            self.view.data = b""
        if self._file is not None:
            try:
                self._file.close()
            except Exception:
                pass
            self._file = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False
