"""Load the optional desktop LZ4 decoder for XP3 imports."""

import platform
import sys
from functools import lru_cache
from pathlib import Path


_LIBRARIES = {
    "win32": ("rpkrkr_xp3.dll", {"amd64", "x86_64"}),
    "linux": ("librpkrkr_xp3.so", {"amd64", "x86_64"}),
    "darwin": ("librpkrkr_xp3.dylib", {"arm64", "aarch64", "amd64", "x86_64"}),
}


@lru_cache(maxsize=1)
def load():
    platform_info = _LIBRARIES.get(sys.platform)
    if platform_info is None or sys.maxsize <= 2**32:
        return None
    name, machines = platform_info
    if platform.machine().lower() not in machines:
        return None

    try:
        import ctypes

        library = ctypes.CDLL(str(Path(__file__).resolve().with_name(name)))
        abi = library.rpkrkr_xp3_abi
        abi.argtypes = ()
        abi.restype = ctypes.c_uint
        if abi() != 1:
            return None
        decode = library.rpkrkr_xp3_lz4_block
        decode.argtypes = (ctypes.c_char_p, ctypes.c_size_t, ctypes.c_void_p,
                           ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t))
        decode.restype = ctypes.c_int
    except (ImportError, OSError, AttributeError):
        return None

    def decode_block(data):
        length = ctypes.c_size_t()
        if not decode(data, len(data), None, 0, ctypes.byref(length)):
            return None
        size = length.value
        if not size:
            return b""
        if size > sys.maxsize:
            return None
        output = ctypes.create_string_buffer(size)
        if decode(data, len(data), output, size, ctypes.byref(length)) and length.value == size:
            return output.raw
        return None

    return decode_block
