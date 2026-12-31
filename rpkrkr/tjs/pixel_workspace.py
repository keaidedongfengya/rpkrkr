"""Private, caller-scoped scratch storage for synchronous pixel operations."""

from array import array
from threading import get_ident


DEFAULT_BYTES = 16 * 1024 * 1024


class PixelWorkspace:
    __slots__ = ("_owner", "_limit", "_bytes", "_buffers")

    def __init__(self, limit):
        if type(limit) is not int:
            raise TypeError("Pixel workspace budget must be an integer")
        if limit < 0:
            raise ValueError("Pixel workspace budget must be nonnegative")
        self._owner = get_ident()
        self._limit = limit
        self._bytes = 0
        self._buffers = {}

    def check(self):
        if self._owner != get_ident():
            raise RuntimeError("Pixel workspace is closed or belongs to another thread")

    def close(self):
        self._buffers.clear()
        self._bytes = 0
        self._owner = None

    def _buffer(self, slot, size, create):
        self.check()
        saved = self._buffers.get(slot)
        if saved is not None:
            if saved[0] == size:
                return saved[1]
            self._bytes -= saved[0]
            del self._buffers[slot]
            # Allow the old allocation to be released before creating a new one.
            del saved
        if size > self._limit - self._bytes:
            return None
        try:
            data = create()
        except MemoryError:
            return None
        self._buffers[slot] = (size, data)
        self._bytes += size
        return data

    def snapshot(self, source):
        length = len(source)
        data = self._buffer("source", length, lambda: bytearray(length))
        if data is None:
            return bytes(source)
        data[:] = source
        return data

    def blur_columns(self, slot, width):
        # C stores four 64-bit sums per column, with natural alignment.
        return self._buffer(slot, width * 32, lambda: array("q", [0]) * (width * 4))
