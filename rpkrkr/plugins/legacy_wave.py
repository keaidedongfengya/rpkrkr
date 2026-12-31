"""TCWF and Microsoft ADPCM decoding for the legacy wave plugins."""

import struct
from array import array

from . import PythonPlugin
from ..tjs.wave_pcm import WavePCM


_ADAPT = (230, 230, 230, 230, 307, 409, 512, 614, 768, 614, 512, 409, 307, 230, 230, 230)
_COEFFICIENTS = ((256, 0), (512, -256), (0, 0), (192, 64), (240, 0), (460, -208), (392, -232))
_IMA_ADJUST = (-1, -1, -1, -1, 2, 4, 6, 8)
_IMA_STEPS = (
    7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41, 45,
    50, 55, 60, 66, 73, 80, 88, 97, 107, 118, 130, 143, 157, 173, 190, 209, 230,
    253, 279, 307, 337, 371, 408, 449, 494, 544, 598, 658, 724, 796, 876, 963,
    1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066, 2272, 2499, 2749, 3024, 3327,
    3660, 4026, 4428, 4871, 5358, 5894, 6484, 7132, 7845, 8630, 9493, 10442,
    11487, 12635, 13899, 15289, 16818, 18500, 20350, 22385, 24623, 27086, 29794, 32767,
)


def _read(stream, size):
    data = stream.read(size)
    if len(data) != size:
        raise ValueError("Truncated ADPCM stream")
    return data


def _clip(sample):
    return max(-32768, min(32767, sample))


def _predict(previous, older, delta, nibble, coefficients):
    c1, c2 = coefficients
    estimate = (previous * c1 + older * c2) >> 8
    value = _clip(estimate + delta * (nibble if nibble < 8 else nibble - 16))
    return value, max(16, (_ADAPT[nibble] * delta) >> 8)


def decode_tcwf(stream):
    if stream.read(6) != b"TCWF0\x1a":
        return None
    channels, rate, blocks, block_size, frames = struct.unpack("<BxIIII", _read(stream, 18))
    if channels not in (1, 2) or not rate or frames < 2 or block_size < 32 + frames - 2:
        raise ValueError("Invalid TCWF header")
    data_start = stream.tell()
    size = stream.seek(0, 2) - data_start
    stream.seek(data_start)
    if size % (channels * block_size):
        raise ValueError("Truncated TCWF block")
    available = size // (channels * block_size)
    if blocks and blocks > available:
        raise ValueError("Invalid TCWF block count")
    output = array("h")
    for _ in range(blocks or available):
        decoded = []
        for _ in range(channels):
            block = _read(stream, block_size)
            first, second, delta, predictor, step_index = struct.unpack_from("<hhhBB", block)
            if predictor >= len(_COEFFICIENTS) or step_index >= len(_IMA_STEPS):
                raise ValueError("Invalid TCWF predictor")
            values = array("h", (first, second))
            payload = block[32:32 + frames - 2]
            for byte in payload:
                value, delta = _predict(values[-1], values[-2], delta, byte & 15, _COEFFICIENTS[predictor])
                values.append(value)
            residual = 0
            for index, byte in enumerate(payload, 2):
                nibble = byte >> 4
                step = _IMA_STEPS[step_index]
                difference = (step >> 3) + ((step >> 2) if nibble & 1 else 0)
                difference += ((step >> 1) if nibble & 2 else 0) + (step if nibble & 4 else 0)
                residual = _clip(residual + (-difference if nibble & 8 else difference))
                step_index = max(0, min(88, step_index + _IMA_ADJUST[nibble & 7]))
                values[index] = _clip(values[index] + residual)
            for position, adjustment in struct.iter_unpack("<Hh", block[8:32]):
                if adjustment:
                    if position >= frames:
                        raise ValueError("Invalid TCWF peak position")
                    values[position] = _clip(values[position] - adjustment)
            decoded.append(values)
        if channels == 1:
            output.extend(decoded[0])
        else:
            for pair in zip(*decoded):
                output.extend(pair)
    return WavePCM(rate, channels, output)


def decode_ms_adpcm(stream):
    header = stream.read(12)
    if not header.startswith(b"RIFF") or header[8:12] != b"WAVE":
        return None
    info, data, frame_count = None, None, None
    end = int.from_bytes(header[4:8], "little") + 8
    while stream.tell() + 8 <= end:
        tag, size = struct.unpack("<4sI", _read(stream, 8))
        if stream.tell() + size > end:
            raise ValueError("Invalid WAV chunk size")
        if tag == b"fmt ":
            info = _read(stream, size)
            if len(info) < 2 or struct.unpack_from("<H", info)[0] != 2:
                return None
        elif tag == b"data":
            data = (stream.tell(), size)
            stream.seek(size, 1)
        elif tag == b"fact" and size >= 4:
            frame_count = struct.unpack("<I", _read(stream, 4))[0]
            stream.seek(size - 4, 1)
        else:
            stream.seek(size, 1)
        if size & 1:
            stream.seek(1, 1)
    if info is None or data is None or len(info) < 22:
        raise ValueError("Missing Microsoft ADPCM format or data")
    _, channels, rate, _, block_size, bits, _, frames, predictors = struct.unpack_from("<HHIIHHHHH", info)
    if (channels not in (1, 2) or not rate or bits != 4 or not predictors
            or len(info) < 22 + predictors * 4 or block_size < channels * 7 or frames < 2
            or (frames - 2) * channels > (block_size - channels * 7) * 2):
        raise ValueError("Invalid Microsoft ADPCM format")
    coefficients = tuple(struct.iter_unpack("<hh", info[22:22 + predictors * 4]))
    output = array("h")
    position, remaining = data
    stream.seek(position)
    while remaining:
        size = min(block_size, remaining)
        if size < channels * 7:
            raise ValueError("Truncated Microsoft ADPCM block")
        block = _read(stream, size)
        remaining -= size
        modes = block[:channels]
        if any(mode >= predictors for mode in modes):
            raise ValueError("Invalid Microsoft ADPCM predictor")
        deltas = list(struct.unpack_from("<" + "H" * channels, block, channels))
        previous = list(struct.unpack_from("<" + "h" * channels, block, channels * 3))
        older = list(struct.unpack_from("<" + "h" * channels, block, channels * 5))
        output.extend(older)
        output.extend(previous)
        count = 0
        for byte in block[channels * 7:]:
            for nibble in (byte >> 4, byte & 15):
                if count == (frames - 2) * channels:
                    break
                channel = count % channels
                sample, deltas[channel] = _predict(previous[channel], older[channel], deltas[channel],
                                                   nibble, coefficients[modes[channel]])
                older[channel], previous[channel] = previous[channel], sample
                output.append(sample)
                count += 1
    if frame_count is not None:
        del output[frame_count * channels:]
    return WavePCM(rate, channels, output)


def install_ms_adpcm(context):
    context.audio_decoder(".wav", decode_ms_adpcm)


def install_tcwf(context):
    context.audio_decoder(".tcw", decode_tcwf)


PLUGINS = (
    PythonPlugin("wumsadp.dll", install_ms_adpcm),
    PythonPlugin("wutcwf.dll", install_tcwf),
)
