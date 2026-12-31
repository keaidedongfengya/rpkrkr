"""Transport for the optional TJS kernels in the browser."""

from base64 import b64decode
from functools import lru_cache
from json import dumps, loads
from pathlib import Path
from struct import Struct
from tempfile import TemporaryDirectory

from .native_accel import _MAX_ESCAPE_BYTES
from .source_native import SOURCE_SPAN_STRING, default_source_scan_tables, encode_source


_SPAN = Struct("<5I")
_MAX_SOURCE_BYTES = 8 * 1024 * 1024
_REQUEST_FAILED = (AttributeError, ImportError, OSError, MemoryError, RuntimeError, TypeError, ValueError)
_MIN_USEFUL_SPANS = 24
_MIN_USEFUL_CHARACTERS = 192
_SHORT_BATCH_LIMIT = 8
_execution_bridges = {}


@lru_cache(maxsize=1)
def _emscripten_module():
    try:
        import emscripten
    except ImportError:
        return None
    return emscripten


def _request(browser, *args):
    arguments = dumps(args, ensure_ascii=True, separators=(",", ":"))
    return loads(browser.run_script_string(
        "typeof globalThis.rpkrkrTjsSourceScanner === 'function' ? "
        "globalThis.rpkrkrTjsSourceScanner(FS, ..." + arguments + ") : 'null'"
    ))


def escape_bytes(encoded):
    """Run the optional WASM escape kernel with lossless UTF-8 transport."""
    if not 0 < len(encoded) <= _MAX_ESCAPE_BYTES:
        return None
    browser = _emscripten_module()
    if browser is None:
        return None
    try:
        if browser.run_script_int("globalThis.rpkrkrTjsSourceScanner?.canEscape === true ? 1 : 0") != 1:
            return None
        with TemporaryDirectory(prefix="rpkrkr-tjs-") as directory:
            path = Path(directory) / "escape"
            path.write_bytes(encoded)
            written = _request(browser, "escape", str(path), len(encoded))
            if type(written) is not int or not 0 <= written <= len(encoded) * 4:
                return None
            with path.open("rb") as file:
                result = file.read(written + 1)
            if len(result) == written:
                return result.decode("utf-8", "surrogatepass")
    except _REQUEST_FAILED:
        pass
    return None


def packet_runner(action, limit):
    """Use a bounded in-place WASM request with an uncommitted reply buffer."""
    browser = _emscripten_module()
    if browser is None:
        return None
    capability = {"eval": "canEval", "vm": "canVM"}.get(action)
    if capability is None:
        return None
    bridge = _execution_bridges.get(action)
    if bridge is None or bridge[0] is not browser or bridge[1] != limit:
        bridge = (browser, limit, *_execution_bridge(browser, action, capability, limit))
        _execution_bridges[action] = bridge
    ready, run = bridge[2:]
    return run if ready() else None


def _execution_bridge(browser, action, capability, limit):
    confirmed = False

    def ready():
        nonlocal confirmed
        if not confirmed:
            try:
                confirmed = browser.run_script_int(
                    "globalThis.rpkrkrTjsSourceScanner?." + capability + " === true ? 1 : 0") == 1
            except _REQUEST_FAILED:
                pass
        # A missing WASM can finish downloading between two calls. Remember
        # only confirmed availability. An individual request can still fail.
        return confirmed

    def run(packet):
        if type(packet) is not bytearray or not 0 < len(packet) <= limit:
            return False
        size = len(packet)
        try:
            with TemporaryDirectory(prefix="rpkrkr-tjs-") as directory:
                path = Path(directory) / "execution"
                path.write_bytes(packet)
                status = _request(browser, action, str(path), size)
                if type(status) is not int or status != 1:
                    return False
                with path.open("rb") as file:
                    result = file.read(size + 1)
            if len(result) != size:
                return False
            packet[:] = result
            return True
        except _REQUEST_FAILED:
            return False

    return ready, run


class WebSourceScanner:
    __slots__ = ("browser", "handle", "length", "capacity", "short_batches", "last_tag")

    def __init__(self, browser, handle, length, capacity, literals=False):
        self.browser = browser
        self.handle = handle
        self.length = length
        self.capacity = capacity
        self.short_batches = 0
        self.last_tag = SOURCE_SPAN_STRING if literals else 2

    @classmethod
    def open(cls, source, *, capacity, literals=False):
        length = len(source)
        if not length or length > _MAX_SOURCE_BYTES // (1 if source.isascii() else 4):
            return None
        browser = _emscripten_module()
        if browser is None:
            return None
        handle = result = None
        try:
            if browser.run_script_int("typeof globalThis.rpkrkrTjsSourceScanner === 'function' ? 1 : 0") != 1:
                return None
            encoded, width = encode_source(source)
            ident, operators, operator_stride = default_source_scan_tables()
            with TemporaryDirectory(prefix="rpkrkr-tjs-") as directory:
                path = Path(directory) / "source"
                with path.open("wb") as file:
                    file.write(encoded)
                    file.write(ident)
                    file.write(operators)
                options = (2,) if literals else ()
                handle = _request(browser, "open", str(path), length, width, operator_stride, capacity, *options)
            if type(handle) is int and handle > 0:
                result = cls(browser, handle, length, capacity, literals)
        except _REQUEST_FAILED:
            pass
        finally:
            if result is None and type(handle) is int and handle > 0:
                try:
                    _request(browser, "close", handle)
                except _REQUEST_FAILED:
                    pass
        return result

    def read(self, pos, col):
        if self.handle is None:
            return None
        try:
            reply = _request(self.browser, "read", self.handle, pos, col)
            if not isinstance(reply, list) or len(reply) != 5:
                return None
            new_pos, lines, new_col, count, encoded = reply
            if (any(type(item) is not int for item in reply[:4]) or not isinstance(encoded, str)
                    or not pos <= new_pos <= self.length or not 0 <= lines <= new_pos - pos
                    or not 0 < new_col <= col + new_pos - pos or not 0 <= count <= self.capacity):
                return None
            size = _SPAN.size * count
            if len(encoded) != (size + 2) // 3 * 4:
                return None
            spans = b64decode(encoded, validate=True)
            if len(spans) != size:
                return None
            tokens = list(_SPAN.iter_unpack(spans))
            last_end, last_line, last_col = pos, 0, col
            for tag, start, end, line, token_col in tokens:
                if (not 1 <= tag <= self.last_tag or not last_end <= start < end <= new_pos
                        or not last_line <= line <= lines or not end - start < token_col
                        or (line == last_line and token_col != last_col + end - last_end)
                        or (line == lines and new_col != token_col + new_pos - end)):
                    return None
                last_end, last_line, last_col = end, line, token_col
            # Numbers and strings can repeatedly interrupt scanning. Retire this
            # reader if crossings stay expensive, with its last batch uncommitted.
            # The caller resumes Python at the start of that batch.
            if count < _MIN_USEFUL_SPANS and new_pos - pos < _MIN_USEFUL_CHARACTERS:
                self.short_batches += 1
                if self.short_batches >= _SHORT_BATCH_LIMIT:
                    self.close()
                    return None
            else:
                self.short_batches = 0
            return new_pos, lines, new_col, tokens, count == self.capacity
        except _REQUEST_FAILED:
            return None

    def close(self):
        handle, self.handle = self.handle, None
        if handle is not None:
            try:
                _request(self.browser, "close", handle)
            except _REQUEST_FAILED:
                pass
