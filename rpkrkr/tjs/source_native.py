"""Transport for the optional TJS common-token scanner."""

from functools import lru_cache
from struct import Struct

from .native_accel import is_web, native_enabled, native_library


SOURCE_BATCH_CAPACITY = 256
SOURCE_SCAN_SPAN = Struct("=5I")
SOURCE_SPAN_BASES = {3: 10, 4: 8, 6: 16, 7: 2}
SOURCE_SPAN_REAL = 5
SOURCE_SPAN_STRING = 8
_MIN_SOURCE_LENGTH = 256
_MAX_SOURCE_LENGTH = 4 * 1024 * 1024
_MIN_WEB_SOURCE_LENGTH = 1024


def encode_source(source):
    if source.isascii():
        return source.encode("ascii"), 1
    # Keep offsets in Python code points, including lone surrogate characters.
    return source.encode("utf-32-le", "surrogatepass"), 4


def source_scan_tables(operators_by_start):
    identifier = bytes((ch == "_" or ch.isalpha()) + 2 * (ch == "_" or ch.isalnum())
                       for ch in map(chr, range(256)))
    # Each candidate uses four bytes. A zero candidate terminates each group.
    stride = (max(map(len, operators_by_start.values())) + 1) * 4
    groups = []
    for code in range(128):
        operators = operators_by_start.get(chr(code), ())
        group = b"".join(op.encode("ascii").ljust(4, b"\0") for op in operators)
        groups.append(group.ljust(stride, b"\0"))
    return identifier, b"".join(groups), stride


@lru_cache(maxsize=1)
def default_source_scan_tables():
    from .lexer import _OPERATORS_BY_START

    return source_scan_tables(_OPERATORS_BY_START)


@lru_cache(maxsize=1)
def _scan_kernel():
    library = native_library()
    if library is None:
        return None
    from ctypes import POINTER, c_char_p, c_uint32, c_void_p

    scan = getattr(library, "rpkrkr_tjs_scan_literals_v2", None)
    if scan is None:
        scan = getattr(library, "rpkrkr_tjs_scan_common", None)
    if scan is not None:
        scan.argtypes = (c_char_p, c_uint32, c_uint32, POINTER(c_uint32),
                         c_char_p, c_char_p, c_uint32, c_void_p, c_uint32)
        scan.restype = c_uint32
    return scan


class _NativeSourceScanner:
    def __init__(self, scan, encoded, width, identifier, operators, operator_stride):
        from ctypes import c_uint32, create_string_buffer

        self._scan = scan
        self._encoded = encoded
        self._width = width
        self._length = len(encoded) // width
        self._tables = identifier, operators, operator_stride
        self._cursor = (c_uint32 * 3)()
        self._buffer = create_string_buffer(SOURCE_SCAN_SPAN.size * SOURCE_BATCH_CAPACITY)
        self._view = memoryview(self._buffer)

    def read(self, pos, col):
        cursor = self._cursor
        cursor[0], cursor[1], cursor[2] = pos, 0, col
        try:
            count = self._scan(self._encoded, self._length, self._width, cursor,
                               *self._tables, self._buffer, SOURCE_BATCH_CAPACITY)
        except (OSError, MemoryError):
            return None
        if count > SOURCE_BATCH_CAPACITY:
            return None
        spans = SOURCE_SCAN_SPAN.iter_unpack(self._view[:count * SOURCE_SCAN_SPAN.size])
        return cursor[0], cursor[1], cursor[2], spans, count == SOURCE_BATCH_CAPACITY

    def close(self):
        """The caller owns these ctypes buffers for the reader's lifetime."""


def make_source_scanner(source):
    if (type(source) is not str or not _MIN_SOURCE_LENGTH <= len(source) <= _MAX_SOURCE_LENGTH
            or not native_enabled()):
        return None
    try:
        if is_web():
            if len(source) < _MIN_WEB_SOURCE_LENGTH:
                return None
            from .source_web import WebSourceScanner

            return WebSourceScanner.open(source, capacity=SOURCE_BATCH_CAPACITY, literals=True)
        scan = _scan_kernel()
        if scan is None:
            return None
        encoded, width = encode_source(source)
        return _NativeSourceScanner(scan, encoded, width, *default_source_scan_tables())
    except MemoryError:
        return None
