"""Load optional C/WASM kernels for TJS parsing and execution."""

import os
import sys
from functools import lru_cache
from pathlib import Path


_ABI_VERSION = 1
_MIN_ESCAPE_CHARS = 256
_MIN_WEB_ESCAPE_CHARS = 4096
_MAX_ESCAPE_BYTES = 1024 * 1024
_MAX_EVAL_PACKET_BYTES = 1024 * 1024
_MAX_VM_PACKET_BYTES = 4 * 1024 * 1024
_BACKEND_UNAVAILABLE = (AttributeError, ImportError, MemoryError, OSError, RuntimeError, TypeError, ValueError)
_DESKTOP = {
    "win32": ("windows-x86_64", "rpkrkr_tjs.dll"),
    "darwin": ("mac-universal", "librpkrkr_tjs.dylib"),
    "linux": ("linux-x86_64", "librpkrkr_tjs.so"),
}


def native_enabled():
    return os.environ.get("RPKRKR_TJS_NATIVE") != "0"


def is_web():
    return sys.platform == "emscripten" or "RENPY_EMSCRIPTEN" in os.environ


def _library_candidates():
    platform = os.environ.get("RENPY_PLATFORM", "")
    if sys.platform == "ios" or platform.startswith("ios"):
        # The Xcode project links the archive into the running image.
        yield None
        return
    if (sys.platform == "android" or hasattr(sys, "getandroidapilevel")
            or "ANDROID_PRIVATE" in os.environ or platform.startswith("android")):
        yield "librpkrkr_tjs.so"
        return
    if sys.platform not in _DESKTOP:
        return
    override = os.environ.get("RPKRKR_TJS_NATIVE_LIBRARY")
    if override is not None:
        if os.path.isabs(override):
            yield override
        return

    target, filename = _DESKTOP[sys.platform]
    runtime = "py%d-%s" % (sys.version_info.major, target)
    if sys.executable and os.path.isabs(sys.executable):
        try:
            yield Path(sys.executable).resolve().with_name(filename)
        except (OSError, RuntimeError, ValueError):
            pass
    renpy = sys.modules.get("renpy")
    base = getattr(getattr(renpy, "config", None), "renpy_base", None)
    if base and os.path.isabs(base):
        yield Path(base) / "lib" / runtime / filename
    try:
        yield Path(__file__).resolve().parents[2] / "sdk" / "lib" / runtime / filename
    except (OSError, RuntimeError, ValueError):
        pass


@lru_cache(maxsize=1)
def native_library():
    """Return the compatible C library, or None for the normal Python path."""
    if not native_enabled() or is_web():
        return None
    try:
        import ctypes
    except ImportError:
        return None
    for candidate in dict.fromkeys(_library_candidates()):
        try:
            library = ctypes.CDLL(os.fspath(candidate) if candidate is not None else None)
            abi = library.rpkrkr_tjs_abi
            abi.argtypes, abi.restype = (), ctypes.c_uint32
            if abi() == _ABI_VERSION:
                return library
        except (*_BACKEND_UNAVAILABLE, ctypes.ArgumentError):
            continue
    return None


@lru_cache(maxsize=2)
def _native_packet_runner(symbol, limit):
    library = native_library()
    if library is None:
        return None
    try:
        import ctypes

        kernel = getattr(library, symbol)
    except (AttributeError, ImportError):
        return None
    kernel.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
    kernel.restype = ctypes.c_uint32

    def run(packet):
        if type(packet) is not bytearray or not 0 < len(packet) <= limit:
            return False
        try:
            buffer = ctypes.c_ubyte.from_buffer(packet)
            return kernel(ctypes.byref(buffer), len(packet)) == 1
        except (ctypes.ArgumentError, MemoryError, OSError, OverflowError, ValueError):
            return False

    return run


def _packet_runner(action, symbol, limit):
    if not native_enabled():
        return None
    try:
        if is_web():
            from .source_web import packet_runner

            return packet_runner(action, limit)
        return _native_packet_runner(symbol, limit)
    except _BACKEND_UNAVAILABLE:
        return None


def eval_packet_runner():
    """Return the optional source execution runner, or use Python."""
    return _packet_runner("eval", "rpkrkr_tjs_eval_run", _MAX_EVAL_PACKET_BYTES)


def vm_packet_runner():
    """Return the optional compiled-bytecode runner, or use Python."""
    return _packet_runner("vm", "rpkrkr_tjs_vm_packet", _MAX_VM_PACKET_BYTES)


def vm_validation_runner():
    """Return the optional TJS2100 layout validator."""
    return _packet_runner("vm", "rpkrkr_tjs_vm_packet", _MAX_VM_PACKET_BYTES)


@lru_cache(maxsize=1)
def _escape_kernel():
    library = native_library()
    if library is None:
        return None
    try:
        import ctypes

        escape = library.rpkrkr_tjs_escape_c
    except (AttributeError, ImportError):
        return None
    escape.argtypes = (ctypes.c_char_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32)
    escape.restype = ctypes.c_uint32
    return escape


def escape_c(text):
    """Escape one exact Python string with the optional native kernel."""
    if (type(text) is not str or not _MIN_ESCAPE_CHARS <= len(text) <= _MAX_ESCAPE_BYTES
            or not native_enabled()):
        return None
    try:
        if is_web():
            if len(text) < _MIN_WEB_ESCAPE_CHARS:
                return None
            from .source_web import escape_bytes

            return escape_bytes(text.encode("utf-8", "surrogatepass"))
        escape = _escape_kernel()
        if escape is None:
            return None

        import ctypes
        encoded = text.encode("utf-8", "surrogatepass")
        if len(encoded) > _MAX_ESCAPE_BYTES:
            return None
        capacity = len(encoded) * 4
        output = bytearray(capacity)
        buffer = ctypes.byref(ctypes.c_ubyte.from_buffer(output))
        written = escape(encoded, len(encoded), buffer, capacity)
        if written == 0xFFFFFFFF or written > capacity:
            return None
        # Every escape grows its input. A NUL can offset that growth by
        # truncating the input, so equal length alone cannot prove a no-op.
        if written == len(encoded) and b"\0" not in encoded:
            return text
        return bytes(output[:written]).decode("utf-8", "surrogatepass")
    except (MemoryError, UnicodeError, OSError, ValueError):
        return None
