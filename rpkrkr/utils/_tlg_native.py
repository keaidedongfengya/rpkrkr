"""Load the optional desktop TLG5/6 decoder for XP3 imports."""

import platform
import sys
from functools import lru_cache
from pathlib import Path


_LIBRARIES = {
    "win32": ("rpkrkr_tlg.dll", {"amd64", "x86_64"}),
    "linux": ("librpkrkr_tlg.so", {"amd64", "x86_64"}),
    "darwin": ("librpkrkr_tlg.dylib", {"arm64", "aarch64", "amd64", "x86_64"}),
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
        abi = library.rpkrkr_tlg_abi
        abi.argtypes = ()
        abi.restype = ctypes.c_uint
        if abi() != 1:
            return None
        decode = library.rpkrkr_tlg_decode
        decode.argtypes = (ctypes.c_char_p, ctypes.c_size_t, ctypes.c_size_t,
                           ctypes.c_uint, ctypes.c_uint, ctypes.c_uint, ctypes.c_uint,
                           ctypes.c_void_p, ctypes.c_size_t)
        decode.restype = ctypes.c_int
    except (ImportError, OSError, AttributeError):
        return None

    def decode_rgba(data, offset, version, width, height, colors):
        # Check for the minimum amount of input before reserving the output.
        body_size = len(data) - offset
        if version == 5:
            if body_size < 4:
                return None
            rows = max(1, min(height, int.from_bytes(data[offset:offset + 4], "little")))
            blocks = (height + rows - 1) // rows
            if body_size < 4 + blocks * (4 + 6 * colors):
                return None
        elif body_size < 8 + 5 * colors * ((height + 7) // 8):
            return None

        size = width * height * 4
        buffer = ctypes.create_string_buffer(size)
        if decode(bytes(data), len(data), offset, version, width, height, colors, buffer, size):
            return buffer.raw
        return None

    return decode_rgba
