"""Seekable signed 16-bit samples from Ogg Vorbis and MP3 game resources."""

from array import array
from base64 import b64decode
from functools import lru_cache
from json import dumps, loads
from pathlib import Path
import os
import sys
from tempfile import NamedTemporaryFile
from weakref import finalize

from .wave_pcm import SampleSource, _decode_samples


def compressed_format(stream):
    header = stream.read(27)
    if header.startswith(b"OggS\0") and len(header) == 27:
        stream.seek(27 + header[26])
        return 1 if stream.read(7) == b"\x01vorbis" else 0
    if header.startswith(b"ID3") or (len(header) >= 2 and header[0] == 255 and header[1] & 224 == 224):
        return 2
    return 0


def open_compressed_pcm(stream):
    try:
        fmt = compressed_format(stream)
        if not fmt:
            return None
        stream.seek(0)
        decoder = _open_web(stream, fmt) if sys.platform == "emscripten" else _open_native(stream, fmt)
        if decoder is not None:
            stream = None  # The decoder owns the stream.
        return decoder
    finally:
        if stream is not None:
            stream.close()


class CompressedPCM(SampleSource):
    def __init__(self, stream, api, handle, rate, channels):
        self.api = api
        self.handle = handle
        self._release = finalize(self, self._close, api, handle, stream)
        self._release.atexit = False
        self.rate = rate
        self.channels = channels
        self._frames = api.frames(handle)
        self._cache_start = -1
        self._cache = array("h")

    @property
    def frames(self):
        return self._frames

    def _read_interleaved(self, first, count):
        start = self._cache_start
        cached = len(self._cache) // self.channels
        if start <= first and first + count <= start + cached:
            offset = (first - start) * self.channels
            return self._cache[offset:offset + count * self.channels]

        # Retain a little history for negative sampleAhead and advancing calls.
        if not start <= first < start + cached:
            self._cache_start = start = max(0, first - 1024)
            self._cache = array("h")
            cached = 0
        elif first > start + 4096:
            discard = first - start - 1024
            del self._cache[:discard * self.channels]
            self._cache_start = start = start + discard
            cached -= discard
        need = first + count - start - cached
        while need > 0:
            read = max(2048, min(need, 8192))
            result = self.api.read(self.handle, start + cached, read, self.channels)
            self._cache.extend(result)
            frames = len(result) // self.channels
            cached += frames
            need -= frames
            if frames < read:
                if self._frames < 0:
                    self._frames = self.api.frames(self.handle)
                break
        offset = (first - start) * self.channels
        result = self._cache[offset:offset + count * self.channels]
        if len(self._cache) > 8192 * self.channels:
            discard = len(self._cache) // self.channels - 8192
            del self._cache[:discard * self.channels]
            self._cache_start += discard
        return result

    def close(self):
        self._release()

    @staticmethod
    def _close(api, handle, stream):
        try:
            api.close(handle)
        finally:
            stream.close()


class _NativeAPI:
    def __init__(self, library):
        from ctypes import CFUNCTYPE, POINTER, c_int, c_int16, c_int64, c_size_t, c_void_p

        self.library = library
        self.on_read = CFUNCTYPE(c_size_t, c_void_p, c_void_p, c_size_t)
        self.on_seek = CFUNCTYPE(c_int, c_void_p, c_int64, c_int)
        self.on_tell = CFUNCTYPE(c_int64, c_void_p)
        self.samples = c_int16
        signatures = {
            "open": (c_void_p, c_int, c_void_p, self.on_read, self.on_seek, self.on_tell),
            "close": (None, c_void_p),
            "rate": (c_int, c_void_p),
            "channels": (c_int, c_void_p),
            "frames": (c_int64, c_void_p),
            "read": (c_int, c_void_p, c_int64, c_int, POINTER(c_int16)),
        }
        for name, (result, *arguments) in signatures.items():
            fn = getattr(library, "rpkrkr_pcm_" + name)
            fn.restype, fn.argtypes = result, arguments
            setattr(self, "_read" if name == "read" else name, fn)

    def read(self, handle, first, count, channels):
        from ctypes import string_at

        output = (self.samples * (count * channels))()
        frames = self._read(handle, first, count, output)
        return _decode_samples(string_at(output, frames * channels * 2), 2)


@lru_cache(maxsize=1)
def _native_library():
    from ctypes import CDLL

    if sys.platform == "ios" or os.environ.get("RENPY_PLATFORM", "").startswith("ios-"):
        candidates = (None,)
    elif hasattr(sys, "getandroidapilevel"):
        candidates = ("librpkrkr_audio_pcm.so",)
    else:
        targets = {
            "win32": ("windows-x86_64", "rpkrkr_audio_pcm.dll"),
            "darwin": ("mac-universal", "librpkrkr_audio_pcm.dylib"),
            "linux": ("linux-x86_64", "librpkrkr_audio_pcm.so"),
        }
        if sys.platform not in targets:
            return None
        target, filename = targets[sys.platform]
        runtime = "py%d-%s" % (sys.version_info.major, target)
        renpy = sys.modules.get("renpy")
        base = getattr(getattr(renpy, "config", None), "renpy_base", None)
        candidates = [Path(sys.executable).resolve().with_name(filename)]
        if base:
            candidates.append(Path(base) / "lib" / runtime / filename)
        candidates.append(Path(__file__).resolve().parents[2] / "sdk/lib" / runtime / filename)
    for candidate in candidates:
        try:
            return _NativeAPI(CDLL(os.fspath(candidate) if candidate is not None else None))
        except (AttributeError, OSError):
            continue
    return None


def _open_native(stream, fmt):
    from ctypes import memmove

    api = _native_library()
    if api is None:
        return None

    @api.on_read
    def read(_, buffer, count):
        try:
            data = stream.read(count)
            memmove(buffer, data, len(data))
            return len(data)
        except (OSError, ValueError):
            return 0

    @api.on_seek
    def seek(_, offset, origin):
        try:
            stream.seek(offset, origin)
            return 0
        except (OSError, ValueError):
            return -1

    @api.on_tell
    def tell(_):
        try:
            return stream.tell()
        except (OSError, ValueError):
            return -1

    handle = api.open(fmt, None, read, seek, tell)
    if handle:
        result = CompressedPCM(stream, api, handle, api.rate(handle), api.channels(handle))
        result.callbacks = read, seek, tell
        return result
    return None


class _WebAPI:
    def __init__(self, emscripten):
        self.emscripten = emscripten

    def call(self, *args):
        request = dumps(args, ensure_ascii=True, separators=(",", ":"))
        ok, result = loads(self.emscripten.run_script_string("globalThis.rpkrkrAudioPCM(FS, ..." + request + ")"))
        if not ok:
            raise OSError(result)
        return result

    def frames(self, handle):
        return self.call("frames", handle)

    def read(self, handle, first, count, channels):
        data = self.call("read", handle, first, count, channels)
        return _decode_samples(b64decode(data), 2)

    def close(self, handle):
        self.call("close", handle)


def _open_web(stream, fmt):
    import emscripten
    from renpy.pygame.iostream import IOPath

    if not emscripten.run_script_int("typeof globalThis.rpkrkrAudioPCM === 'function' ? 1 : 0"):
        return None
    api = _WebAPI(emscripten)
    raw = getattr(stream, "raw", stream)
    if isinstance(raw, IOPath):
        handle = api.call("open", raw.path, fmt)
    else:
        # RPA, a mounted ZIP and var:// can expose virtual streams. Stage only
        # the compressed bytes so the Wasm decoder can seek with MEMFS.
        with NamedTemporaryFile(prefix="rpkrkr-audio-") as temporary:
            while chunk := stream.read(256 * 1024):
                temporary.write(chunk)
            temporary.flush()
            handle = api.call("open", temporary.name, fmt)
    if handle:
        return CompressedPCM(stream, api, *handle)
    return None
