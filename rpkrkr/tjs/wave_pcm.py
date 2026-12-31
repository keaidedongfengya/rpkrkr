"""PCM data for WaveSoundBuffer filters and visualization."""

from array import array
from dataclasses import dataclass
from functools import lru_cache
from io import BytesIO
import cmath
import math
import sys
import wave

from .vocoder_native import VocoderKernelError, vocoder_kernel


def write_pcm_samples(target, samples):
    output = memoryview(target).cast("B")
    if sys.byteorder != "little":
        samples.byteswap()
    output[:len(samples) * 2] = samples.tobytes()


class SampleSource:
    def read_samples(self, first, count, channels, loop=None):
        if first < 0 or count <= 0 or channels not in (1, self.channels):
            return array("h")
        start, loop_end = loop if loop is not None else (0, -1)
        end = self.frames
        if loop_end >= 0:
            end = min(end, loop_end) if end >= 0 else loop_end
        data = array("h")
        while count > 0:
            if 0 <= end <= first:
                if loop is None or not 0 <= start < end:
                    break
                first = start + (first - start) % (end - start)
            take = min(count, end - first) if end >= 0 else count
            samples = self._read_interleaved(first, take)
            data.extend(samples)
            frames = len(samples) // self.channels
            count -= frames
            first += frames
            if frames < take:
                # Unindexed MP3 can discover its exact end while reading or seeking.
                end = self.frames
                if loop is None or not 0 <= start < end <= first:
                    break
        if channels == 1 and self.channels > 1:
            data = array("h", (int(sum(data[i:i + self.channels]) / self.channels)
                               for i in range(0, len(data), self.channels)))
        return data


@dataclass
class WavePCM(SampleSource):
    rate: int
    channels: int
    samples: array

    @classmethod
    def read(cls, stream):
        with wave.open(stream, "rb") as source:
            return cls(source.getframerate(), source.getnchannels(),
                       _decode_samples(source.readframes(source.getnframes()), source.getsampwidth()))

    @property
    def frames(self):
        return len(self.samples) // self.channels

    def wav(self):
        output = BytesIO()
        with wave.open(output, "wb") as target:
            target.setparams((self.channels, 2, self.rate, self.frames, "NONE", "not compressed"))
            target.writeframes(self.samples)
        return output.getvalue()

    def _read_interleaved(self, first, count):
        return self.samples[first * self.channels:(first + count) * self.channels]


class WaveFileSamples(SampleSource):
    """Read PCM WAV ranges from a seekable stream without loading the whole track."""

    def __init__(self, stream):
        self._reader = wave.open(stream, "rb")
        self._stream = stream
        self.rate = self._reader.getframerate()
        self.channels = self._reader.getnchannels()
        self.frames = self._reader.getnframes()
        self._width = self._reader.getsampwidth()

    def _read_interleaved(self, first, count):
        if self._reader.tell() != first:
            self._reader.setpos(first)
        return _decode_samples(self._reader.readframes(count), self._width)

    def close(self):
        try:
            self._reader.close()
        finally:
            self._stream.close()


def _decode_samples(data, width):
    if width == 1:
        return array("h", ((value - 128) << 8 for value in data))
    if width == 2:
        result = array("h")
        result.frombytes(data)
    elif width == 4:
        result = array("i")
        result.frombytes(data)
    elif width == 3:
        return array("h", (int.from_bytes(data[i + 1:i + 3], "little", signed=True)
                           for i in range(0, len(data), 3)))
    else:
        raise wave.Error("Unsupported PCM sample width")
    if sys.byteorder != "little":
        result.byteswap()
    return result if width == 2 else array("h", (value >> 16 for value in result))


@lru_cache(maxsize=5)
def _fft_plan(size):
    bits = size.bit_length() - 1
    indices = [0] * size
    for i in range(1, size):
        indices[i] = (indices[i >> 1] >> 1) | ((i & 1) << (bits - 1))
    stages = []
    for stage in range(bits):
        half = 1 << stage
        stages.append(tuple(cmath.rect(1, -math.pi * i / half) for i in range(half)))
    return indices, stages


def _fft(values, inverse=False):
    n = len(values)
    indices, stages = _fft_plan(n)
    if inverse:
        result = [values[i].conjugate() for i in indices]
    else:
        result = [complex(values[i]) for i in indices]
    for weights in stages:
        half = len(weights)
        step = 2 * half
        for start in range(0, n, step):
            for first, weight in enumerate(weights, start):
                second = first + half
                value = result[second] * weight
                result[second] = result[first] - value
                result[first] += value
    if inverse:
        return [value.real / n for value in result]
    return result


class WavePreparationCancelled(Exception):
    pass


@dataclass(frozen=True)
class PreparedWave:
    pcm: WavePCM
    scale: float
    wav: bytes | None


def prepare_wave_pcm(stream, filters, cancel):
    if cancel.is_set():
        raise WavePreparationCancelled
    source = pcm = WavePCM.read(stream)
    scale = 1.0
    for settings in filters:
        pcm, adjustment = apply_phase_vocoder(pcm, *settings, cancel=cancel)
        scale *= adjustment
    if cancel.is_set():
        raise WavePreparationCancelled
    return PreparedWave(pcm, scale, pcm.wav() if pcm is not source else None)


def _vocoder_channel(samples, window, input_hop, output_hop, pitch, frames, cancel, kernel=None):
    size = len(window)
    half = size // 2
    ratio = output_hop / input_hop
    margin = half
    if kernel is None:
        output = array("f", [0.0]) * (frames + size)
        weights = array("f", [0.0]) * len(output)
        padded = array("h", [0]) * margin + samples + array("h", [0]) * size
    previous = [0.0] * (half + 1)
    synth_phase = [0.0] * (half + 1)
    expected = [math.tau * k * input_hop / size for k in range(half + 1)]
    source_bins = [k / pitch for k in range(half + 1)]
    for out_at, in_at in enumerate(range(0, len(samples) + margin, input_hop)):
        if cancel is not None and cancel.is_set():
            raise WavePreparationCancelled
        offset = out_at * output_hop
        if offset >= frames + margin:
            break
        if kernel is None:
            spectrum = _fft([padded[in_at + j] * weight for j, weight in enumerate(window)])
        else:
            spectrum = kernel.forward(in_at)
        phase = [cmath.phase(spectrum[k]) for k in range(half + 1)]
        magnitude = [abs(spectrum[k]) for k in range(half + 1)]
        advance = [ev + math.remainder(now - old - ev, math.tau)
                   for now, old, ev in zip(phase, previous, expected)]
        previous = phase
        for k, src in enumerate(source_bins):
            if src > half:
                spectrum[k] = 0j
                continue
            lower = int(src)
            upper = min(half, lower + 1)
            proportion = src - lower
            m = magnitude[lower] + (magnitude[upper] - magnitude[lower]) * proportion
            step = advance[lower] + (advance[upper] - advance[lower]) * proportion
            if in_at == 0:
                synth_phase[k] = phase[lower]
            else:
                synth_phase[k] = math.remainder(synth_phase[k] + step * pitch * ratio, math.tau)
            spectrum[k] = cmath.rect(m, synth_phase[k])
        if kernel is not None:
            kernel.overlap(offset, spectrum)
            continue
        spectrum[-half + 1:] = [value.conjugate() for value in reversed(spectrum[1:half])]
        signal = _fft(spectrum, inverse=True)
        for j in range(min(size, len(output) - offset)):
            weight = window[j]
            output[offset + j] += signal[j] * weight
            weights[offset + j] += weight * weight
    if kernel is not None:
        return kernel.finish()
    return array("h", (max(-32768, min(32767, round(output[i] / weights[i]))) if weights[i] > 0.01 else 0
                       for i in range(margin, frames + margin)))


def apply_phase_vocoder(pcm, size, overlap, pitch, time_scale, *, cancel=None):
    """Stretch and transpose in the frequency domain while keeping the sample rate."""
    if not all(math.isfinite(scale) and scale > 0 for scale in (pitch, time_scale)):
        raise ValueError("PhaseVocoder playback requires positive finite pitch and time")
    if pitch == time_scale == 1 or not pcm.frames:
        return pcm, 1.0
    if not overlap:
        overlap = 2 if time_scale <= 0.2 else 4 if time_scale <= 1.2 else 8
    input_hop = size // overlap
    if time_scale > (size + 1) / input_hop:
        raise ValueError("PhaseVocoder time does not produce a valid output hop")
    output_hop = int(input_hop * time_scale) & ~1
    if not 0 < output_hop <= size:
        raise ValueError("PhaseVocoder time does not produce a valid output hop")
    scale = output_hop / input_hop
    frames = round(pcm.frames * scale)
    window = [math.sin(math.pi * (i + 0.5) / size) for i in range(size)]
    channels = []
    for ch in range(pcm.channels):
        samples = pcm.samples[ch::pcm.channels]
        try:
            with vocoder_kernel(samples, window, frames) as kernel:
                channel = _vocoder_channel(samples, window, input_hop, output_hop, pitch, frames, cancel, kernel)
        except VocoderKernelError:
            channel = _vocoder_channel(samples, window, input_hop, output_hop, pitch, frames, cancel)
        channels.append(channel)
    output = array("h", [0]) * (frames * pcm.channels)
    for ch, samples in enumerate(channels):
        output[ch::pcm.channels] = samples
    return WavePCM(pcm.rate, pcm.channels, output), scale
