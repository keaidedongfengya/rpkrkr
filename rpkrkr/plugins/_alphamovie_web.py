"""Bridge the C AlphaMovie decoder to Ren'Py's browser filesystem."""

from functools import lru_cache
from json import dumps, loads
from shutil import copyfileobj
from tempfile import NamedTemporaryFile
from types import SimpleNamespace


class WebDecoder:
    def __init__(self, emscripten):
        self.emscripten = emscripten

    def _call(self, operation, *args):
        request = dumps([operation, *args], separators=(",", ":"))
        ok, result = loads(self.emscripten.run_script_string(
            "globalThis.rpkrkrAlphaMovie(FS, ..." + request + ")"))
        if not ok:
            raise ValueError(result)
        return result

    def open_stream(self, stream):
        with NamedTemporaryFile(prefix="rpkrkr-amv-") as temporary:
            copyfileobj(stream, temporary, length=256 * 1024)
            temporary.flush()
            return self._call("open", temporary.name)

    def info(self, handle):
        return SimpleNamespace(**self._call("info", handle))

    def packet(self, handle, index):
        return SimpleNamespace(**self._call("packet", handle, index))

    def compressed_alpha(self, handle, packet):
        with NamedTemporaryFile(prefix="rpkrkr-amv-", buffering=0) as temporary:
            self._call("alpha", handle, packet.alpha_offset, packet.alpha_size, temporary.name)
            return temporary.read()

    def decode_into(self, handle, index, alpha, output):
        with NamedTemporaryFile(prefix="rpkrkr-amv-", buffering=0) as temporary:
            if alpha:
                temporary.write(alpha)
            self._call("decode", handle, index, len(alpha), len(output), temporary.name)
            temporary.seek(0)
            if temporary.readinto(output) != len(output):
                raise ValueError("Decode error.")

    def error_text(self, code):
        return self._call("error", code)

    def close(self, handle):
        self._call("close", handle)


@lru_cache(maxsize=1)
def load():
    import emscripten

    if emscripten.run_script_int("typeof globalThis.rpkrkrAlphaMovie === 'function' ? 1 : 0"):
        return WebDecoder(emscripten)
    return None
