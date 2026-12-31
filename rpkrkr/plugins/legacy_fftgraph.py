"""drawFFTGraph compatibility using the host WaveSoundBuffer's PCM samples."""

import cmath
import math
import struct
from functools import lru_cache

from . import PythonPlugin
from .tjs import NULL, TjsObject, TjsRuntimeError, to_int
from ..tjs.layer_pixels import rgba
from ..tjs.wave_pcm import _fft
from .legacy_layer import _layer_pixels, _redraw_pixels
from .legacy_parsers import require


_COUNT = 2048
_WINDOW = tuple(math.sin(math.pi * (i + 0.5) / _COUNT) * 4 / (32768 * _COUNT) for i in range(_COUNT))
_PHASE = tuple(cmath.rect(0.5, -math.pi * k / (2 * _COUNT)) for k in range(_COUNT))
_FIRE = tuple(bytes(rgba(color)) for color in (
    0xff20ff00, 0xff40ff00, 0xff60ff00, 0xff80ff00, 0xffa0ff00, 0xffc0ff00,
    0xffe0ff00, 0xffffff00, 0xffffe000, 0xffffc000, 0xffffa000, 0xffff8000,
    0xffff6000, 0xffff4000, 0xffff2000, 0xffffff00,
))


def _spectrum(samples):
    if not any(samples):
        return [0.0] * _COUNT
    windowed = [sample * gain for sample, gain in zip(samples, _WINDOW)]
    frequencies = _fft(windowed + [-value for value in reversed(windowed)])
    # Ooura DST-II stores the Nyquist term at index zero. Both low indices
    # are cleared by the original plugin.
    return [0.0, 0.0] + [abs((frequencies[k] * _PHASE[k]).imag) for k in range(2, _COUNT)]


@lru_cache(maxsize=32)
def _bands(count, cutoff):
    stops = [min(_COUNT, int(_COUNT ** (1 / cutoff + i * (1 - 1 / cutoff) / count)))
             for i in range(count + 1)]
    return tuple((a, min(_COUNT, max(a + 1, b))) for a, b in zip(stops, stops[1:]))


def install(context):
    tjs = context.tjs
    histories = {}

    def draw_fft(this, args):
        require(args, 6, "drawFFTGraph")
        layer, sound = args[:2]
        pixels = _layer_pixels(context, layer)
        x, y, width, height = map(to_int, args[2:6])
        if width <= 0 or height <= 0:
            return
        if x < 0 or y < 0 or x + width > pixels.width or y + height > pixels.height:
            raise TjsRuntimeError("drawFFTGraph rectangle is outside the image")
        options = args[6] if len(args) > 6 else NULL

        def option(name, default):
            value = tjs.get_member(options, name) if isinstance(options, TjsObject) and options is not NULL else None
            return default if value is None else to_int(value)

        display = option("type", 0)
        if display not in (0, 1):
            return
        callback = tjs.get_member(sound, "getVisBuffer")
        if not hasattr(callback, "call"):
            raise TjsRuntimeError("drawFFTGraph requires a sound buffer with getVisBuffer")
        pcm = bytearray(_COUNT * 2)
        with context.scoped_pcm_buffer(pcm) as handle:
            count = to_int(tjs.invoke(callback, sound, [handle, _COUNT, 1, 0]))
        frequencies = _spectrum(struct.unpack(f"<{_COUNT}h", pcm)) if count >= _COUNT else [0.0] * _COUNT

        if display == 0:
            count, cutoff, maximum = width, 3.7, height - 1
            fall, hold, peak_fall = (height + 15) // 16, 30, (height + 31) // 32
        else:
            count, thickness = option("division", 16), option("thick", 2)
            if not 1 <= count <= width or not 1 <= thickness <= height:
                raise TjsRuntimeError("Invalid drawFFTGraph division or thickness")
            step = 1000 // (height // thickness)
            maximum = max(0, 1000 - step * 2)
            cutoff, fall, hold, peak_fall = 8, 40, 40, 10

        bars = histories.setdefault((count, cutoff), [[0, 0, 0] for _ in range(count)])
        for bar, (start, end) in zip(bars, _bands(count, cutoff)):
            value = max(frequencies[start:end], default=0)
            db = min(0, max(-70, 20 * math.log10(value))) if value else -70
            level = int(maximum * (1 + db / 70))
            bar[0] = min(maximum, max(level, bar[0] - fall))
            if bar[2] == hold:
                bar[1] = max(0, bar[1] - peak_fall)
            else:
                bar[2] += 1
            if bar[1] < level:
                bar[1], bar[2] = level, 0
            bar[1] = min(maximum, bar[1])

        data = pixels.writable_data()
        stride = pixels.width * 4
        bottom = (y + height - 1) * stride + x * 4
        if display == 0:
            clear, green, peak = bytes(4), bytes(rgba(0xff00ff00)), bytes(rgba(0xff808080))
            for column, (level, highest, _) in enumerate(bars):
                for row in range(height):
                    index = bottom - row * stride + column * 4
                    color = (peak if row == highest else clear if row >= level
                             else green if level - row > 15 else _FIRE[15 - level + row])
                    data[index:index + 4] = color
        else:
            on = bytes(rgba(option("oncolor", 0xff000000)))
            off = bytes(rgba(option("offcolor", 0xffb0b0b0)))
            background = bytes(rgba(option("bgcolor", 0xffc0c0c0)))
            peak = bytes(rgba(option("peakcolor", 0xff707070)))
            band_width = width // count
            for column, (level, highest, _) in enumerate(bars):
                marker = (highest + step - 1) // step if step else (0 if highest == 0 else -1)
                for block in range(height // thickness):
                    row = bottom + column * band_width * 4 - block * thickness * stride
                    data[row:row + band_width * 4] = background * band_width
                    color = peak if block == marker and peak != off else on if level >= block * step else off
                    segment = background + color * (band_width - 1)
                    for offset in range(1, thickness):
                        start = row - offset * stride
                        data[start:start + len(segment)] = segment
        _redraw_pixels(context, layer, pixels, (x, y, width, height))

    context.function("drawFFTGraph", draw_fft)


PLUGINS = (PythonPlugin("fftgraph.dll", install),)
