"""ctypes bridge for the portable AJPM AlphaMovie decoder."""

from ctypes import (
    CDLL, POINTER, Structure, byref, c_char_p, c_int, c_size_t, c_uint8,
    c_int16, c_uint16, c_uint32, c_uint64, c_void_p,
)
from functools import lru_cache
import os
from pathlib import Path
import sys


class MovieInfo(Structure):
    _fields_ = (
        ("frame_count", c_uint32),
        ("fps_scale", c_uint32),
        ("fps_rate", c_uint32),
        ("width", c_uint16),
        ("height", c_uint16),
        ("alpha_encoding", c_uint8),
        ("reserved", c_uint8 * 3),
        ("packet_count", c_uint32),
    )


class _PacketInfo(Structure):
    _fields_ = (
        ("sequence", c_uint32),
        ("left", c_int16),
        ("top", c_int16),
        ("width", c_uint16),
        ("height", c_uint16),
        ("alpha_offset", c_uint64),
        ("alpha_size", c_uint64),
        ("entropy_offset", c_uint64),
        ("entropy_size", c_uint64),
    )


class NativeDecoder:
    def __init__(self, library):
        self.library = library
        library.rpkrkr_amv_open.argtypes = (c_char_p, c_size_t, POINTER(c_int))
        library.rpkrkr_amv_open.restype = c_void_p
        library.rpkrkr_amv_close.argtypes = (c_void_p,)
        library.rpkrkr_amv_close.restype = None
        library.rpkrkr_amv_get_info.argtypes = (c_void_p, POINTER(MovieInfo))
        library.rpkrkr_amv_get_info.restype = c_int
        library.rpkrkr_amv_get_packet.argtypes = (c_void_p, c_uint32, POINTER(_PacketInfo))
        library.rpkrkr_amv_get_packet.restype = c_int
        library.rpkrkr_amv_decode_packet.argtypes = (
            c_void_p, c_uint32, c_char_p, c_size_t, c_void_p, c_size_t,
        )
        library.rpkrkr_amv_decode_packet.restype = c_int
        library.rpkrkr_amv_error_text.argtypes = (c_int,)
        library.rpkrkr_amv_error_text.restype = c_char_p

    def open(self, data):
        error = c_int()
        handle = self.library.rpkrkr_amv_open(data, len(data), byref(error))
        return handle, error.value

    def close(self, handle):
        if handle:
            self.library.rpkrkr_amv_close(handle)

    def info(self, handle):
        info = MovieInfo()
        result = self.library.rpkrkr_amv_get_info(handle, byref(info))
        if result:
            raise ValueError(self.error_text(result))
        return info

    def packet(self, handle, index):
        packet = _PacketInfo()
        result = self.library.rpkrkr_amv_get_packet(handle, index, byref(packet))
        if result:
            raise ValueError(self.error_text(result))
        return packet

    def decode(self, handle, index, alpha, width, height):
        output_size = width * height * 4
        output = bytearray(output_size)
        self.decode_into(handle, index, alpha, output)
        return bytes(output)

    def decode_into(self, handle, index, alpha, output):
        if not isinstance(output, bytearray):
            raise TypeError("AlphaMovie output must be a bytearray")
        output_size = len(output)
        output_buffer = (c_uint8 * output_size).from_buffer(output)
        result = self.library.rpkrkr_amv_decode_packet(
            handle, index, alpha or None, len(alpha), output_buffer, output_size)
        if result:
            raise ValueError(self.error_text(result))

    def error_text(self, code):
        message = self.library.rpkrkr_amv_error_text(code)
        return message.decode("utf-8", errors="replace") if message else "Decode error."


def _desktop_paths(platform, filename):
    runtime = "py{}-{}".format(sys.version_info.major, platform)
    if sys.executable and os.path.isabs(sys.executable):
        yield Path(sys.executable).resolve().parent / filename

    renpy = sys.modules.get("renpy")
    base = getattr(getattr(renpy, "config", None), "renpy_base", None)
    if base and os.path.isabs(base):
        yield Path(base) / "lib" / runtime / filename

    yield Path(__file__).resolve().parents[2] / "sdk" / "lib" / runtime / filename


@lru_cache(maxsize=1)
def load():
    if sys.platform == "ios" or os.environ.get("RENPY_PLATFORM", "").startswith("ios-"):
        candidates = (None,)
    elif sys.platform == "win32":
        candidates = _desktop_paths("windows-x86_64", "rpkrkr_alphamovie.dll")
    elif sys.platform == "darwin":
        candidates = _desktop_paths("mac-universal", "librpkrkr_alphamovie.dylib")
    elif hasattr(sys, "getandroidapilevel"):
        candidates = ("librpkrkr_alphamovie.so",)
    elif sys.platform == "linux":
        bundled = os.path.join(os.path.dirname(sys.executable), "librpkrkr_alphamovie.so")
        candidates = (bundled, *_desktop_paths("linux-x86_64", "librpkrkr_alphamovie.so"))
    else:
        return None

    for candidate in candidates:
        try:
            return NativeDecoder(CDLL(os.fspath(candidate) if candidate is not None else None))
        except (AttributeError, OSError):
            continue
    return None
