"""Optional PhaseVocoder FFT and overlap kernels in the audio PCM library."""

from array import array
from base64 import b64decode, b64encode
from contextlib import contextmanager
from functools import lru_cache
from struct import iter_unpack
import sys


class VocoderKernelError(Exception):
    pass


@lru_cache(maxsize=5)
def _plan(size):
    from .wave_pcm import _fft_plan

    indices, stages = _fft_plan(size)
    weights = array("d", (part for stage in stages for value in stage for part in (value.real, value.imag)))
    return array("I", indices), weights


def _bins(data):
    return [complex(real, imag) for real, imag in iter_unpack("=dd", data)]


def _parts(bins):
    return array("d", (part for value in bins for part in (value.real, value.imag)))


class _NativeKernels:
    def __init__(self, library):
        from ctypes import c_int, c_void_p

        self.forward = library.rpkrkr_pcm_vocoder_forward
        self.forward.argtypes = (c_int,) + (c_void_p,) * 6
        self.forward.restype = None
        self.overlap = library.rpkrkr_pcm_vocoder_overlap
        self.overlap.argtypes = (c_int,) + (c_void_p,) * 7 + (c_int,)
        self.overlap.restype = None
        self.finish = library.rpkrkr_pcm_vocoder_finish
        self.finish.argtypes = c_void_p, c_void_p, c_int, c_void_p
        self.finish.restype = None


@lru_cache(maxsize=1)
def _native_kernels():
    from .compressed_pcm import _native_library

    try:
        api = _native_library()
        return None if api is None else _NativeKernels(api.library)
    except (AttributeError, ImportError, OSError):
        return None


class _NativeChannel:
    def __init__(self, kernels, samples, window, frames):
        self.kernels = kernels
        self.size = size = len(window)
        self.frames = frames
        self.margin = size // 2
        self.window = array("d", window)
        self.plan = _plan(size)
        self.scratch = array("d", [0.0]) * (size * 2)
        self.input = array("h", [0]) * self.margin + samples + array("h", [0]) * size
        self.output = array("f", [0.0]) * (frames + size)
        self.weights = array("f", [0.0]) * len(self.output)
        self.bins = array("d", [0.0]) * (size + 2)
        self.fft_args = tuple(data.buffer_info()[0] for data in (self.window, *self.plan, self.scratch))
        self.input_address = self.input.buffer_info()[0]
        self.output_address = self.output.buffer_info()[0]
        self.weights_address = self.weights.buffer_info()[0]

    def forward(self, offset):
        self.kernels.forward(self.size, self.input_address + offset * 2,
                             *self.fft_args, self.bins.buffer_info()[0])
        return _bins(self.bins)

    def overlap(self, offset, bins):
        data = _parts(bins)
        self.kernels.overlap(self.size, *self.fft_args, data.buffer_info()[0],
                             self.output_address + offset * 4, self.weights_address + offset * 4,
                             min(self.size, len(self.output) - offset))

    def finish(self):
        result = array("h", [0]) * self.frames
        self.kernels.finish(self.output_address + self.margin * 4, self.weights_address + self.margin * 4,
                            self.frames, result.buffer_info()[0])
        return result


def _web_call(api, operation, *args):
    try:
        return api.call(operation, *args)
    except (MemoryError, OSError, RuntimeError, TypeError, ValueError) as error:
        raise VocoderKernelError from error


def _web_kernels():
    from .compressed_pcm import _WebAPI

    try:
        import emscripten

        if emscripten.run_script_int("typeof globalThis.rpkrkrAudioPCM === 'function' ? 1 : 0"):
            api = _WebAPI(emscripten)
            if _web_call(api, "vocoder_available"):
                return api
    except (ImportError, VocoderKernelError):
        pass
    return None


class _WebChannel:
    _CHUNK = 64 * 1024

    def __init__(self, api, handle, frames):
        self.api = api
        self.handle = handle
        self.frames = frames

    def call(self, operation, *args):
        return _web_call(self.api, operation, self.handle, *args)

    def write(self, name, offset, data):
        view = memoryview(data).cast("B")
        for start in range(0, len(view), self._CHUNK):
            chunk = b64encode(view[start:start + self._CHUNK]).decode("ascii")
            self.call("vocoder_write", name, offset + start, chunk)

    def forward(self, offset):
        data = self.call("vocoder_forward", offset)
        return _bins(b64decode(data))

    def overlap(self, offset, bins):
        encoded = b64encode(_parts(bins)).decode("ascii")
        self.call("vocoder_overlap", offset, encoded)

    def finish(self):
        self.call("vocoder_finish")
        result = array("h")
        for first in range(0, self.frames, self._CHUNK // 2):
            count = min(self._CHUNK // 2, self.frames - first)
            result.frombytes(b64decode(self.call("vocoder_read", first, count)))
        return result

    def close(self):
        try:
            self.call("vocoder_close")
        except VocoderKernelError:
            pass


def _separate_complex_products():
    above = 1.0 + 2.0 ** -52
    below = 1.0 - 2.0 ** -52
    # The exact product differs from 1 although each binary64 product rounds to 1.
    return (complex(above, above) * complex(below, below)).real == 0 and (
        complex(above, above) * complex(-below, below)).imag == 0


@contextmanager
def vocoder_kernel(samples, window, frames):
    size = len(window)
    if (not 64 <= size <= 32768 or size & (size - 1) or frames >= 2**31
            or not _separate_complex_products()):
        yield None
        return
    if sys.platform != "emscripten":
        kernels = _native_kernels()
        yield _NativeChannel(kernels, samples, window, frames) if kernels is not None else None
        return

    api = _web_kernels()
    channel = None
    try:
        if api is not None:
            handle = _web_call(api, "vocoder_open", size, len(samples), frames)
            if handle:
                channel = _WebChannel(api, handle, frames)
                indices, weights = _plan(size)
                channel.write("indices", 0, indices)
                channel.write("twiddles", 0, weights)
                channel.write("window", 0, array("d", window))
                channel.write("input", size, samples)  # The left padding is size / 2 int16 samples.
        yield channel
    finally:
        if channel is not None:
            channel.close()
