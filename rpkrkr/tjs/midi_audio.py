"""Render Standard MIDI Files to stereo WAV using the rpkrkr PCM backend."""

from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from shutil import copyfileobj
from struct import Struct, unpack_from
import sys
from tempfile import TemporaryDirectory
import wave
from zipfile import ZipFile

from .compressed_pcm import _native_library, _WebAPI


MIDI_SUFFIXES = (".mid", ".midi", ".smf", ".mdi")
RATE = 32000
MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_INIT_BYTES = 16384
MAX_FRAMES = 600 * RATE
MAX_EVENTS = 200_000
BANK_NAME = "FluidR3Mono_GM2.SF2.zip"
BANK_MEMBER = "FluidR3Mono_GM2.SF2"
MAX_BANK_BYTES = 128 * 1024 * 1024
_EVENT = Struct("<IBBBx")


def _vlq(data, offset):
    value = 0
    for _ in range(4):
        if offset >= len(data):
            break
        byte = data[offset]
        offset += 1
        value = (value << 7) | (byte & 127)
        if byte < 128:
            return value, offset
    raise ValueError("invalid MIDI variable-length number")


def _reset_message(raw):
    return (
        len(raw) == 4 and raw[0] == 0x7e and raw[2] == 9 and raw[3] in (1, 2, 3)
        or len(raw) == 9 and raw[:1] == b"\x41" and raw[2:8] == b"\x42\x12\x40\x00\x7f\x00"
        or len(raw) == 7 and raw[:1] == b"\x43" and raw[2:] == b"\x4c\x00\x00\x7e\x00"
    )


def initialization(data):
    """Read KiriKiri's raw MIDI bytes. FF 00 inserts a 50 ms wait."""
    frame = index = status = 0
    events = []
    while index < len(data):
        byte = data[index]
        if data[index:index + 2] == b"\xff\x00":
            frame += RATE // 20
            index += 2
            status = 0
        elif byte == 0xf0:
            end = data.find(b"\xf7", index + 1)
            if end < 0:
                break
            if _reset_message(data[index + 1:end]):
                events.append((frame, 0xff, 0, 0))
            index = end + 1
            status = 0
        elif byte >= 0xf0:
            index += 1
            if byte < 0xf8:
                status = 0
        else:
            if byte >= 0x80:
                status = byte
                index += 1
            if not status:
                index += 1
                continue
            size = 1 if status >> 4 in (12, 13) else 2
            if index + size > len(data):
                break
            args = data[index:index + size]
            if max(args) >= 128:
                status = 0
                continue
            events.append((frame, status, args[0], args[1] if size == 2 else 0))
            index += size
    return events, frame


def _track(data):
    position = status = tick = 0
    while position < len(data):
        delta, position = _vlq(data, position)
        tick += delta
        if position == len(data):
            raise ValueError("missing MIDI event")
        kind = data[position]
        if kind >= 0x80:
            position += 1
        elif status:
            kind = status
        else:
            raise ValueError("missing MIDI running status")
        if kind < 0xf0:
            size = 1 if kind >> 4 in (12, 13) else 2
            if position + size > len(data) or max(data[position:position + size]) >= 128:
                raise ValueError("incomplete MIDI channel event")
            yield tick, kind, data[position], data[position + 1] if size == 2 else 0
            position += size
            status = kind
        else:
            status = 0
            if kind == 0xff:
                if position >= len(data):
                    raise ValueError("incomplete MIDI meta event")
                meta = data[position]
                size, position = _vlq(data, position + 1)
            elif kind in (0xf0, 0xf7):
                meta = None
                size, position = _vlq(data, position)
            else:
                raise ValueError("unsupported MIDI system event")
            end = position + size
            if end > len(data):
                raise ValueError("truncated MIDI event")
            if meta == 0x2f:
                break
            if meta == 0x51 and size == 3:
                yield tick, 0, int.from_bytes(data[position:end], "big"), 0
            if kind == 0xf0 and size and data[end - 1] == 0xf7 and _reset_message(data[position:end - 1]):
                yield tick, 0xff, 0, 0
            position = end
    yield tick, 1, 0, 0  # Preserve trailing time from End Of Track.


def _smf(data):
    if data[:4] != b"RIFF" or data[8:12] != b"RMID":
        return data
    position = 12
    while position + 8 <= len(data):
        size = unpack_from("<I", data, position + 4)[0]
        end = position + 8 + size
        if end > len(data):
            break
        if data[position:position + 4] == b"data":
            return data[position + 8:end]
        position = end + (size & 1)
    raise ValueError("missing RMID data chunk")


def midi_packet(data, initial=b""):
    if len(data) > MAX_FILE_BYTES or len(initial) > MAX_INIT_BYTES:
        raise ValueError("MIDI file or initialization exceeds the playback limit")
    data = _smf(data)
    if len(data) < 14 or data[:4] != b"MThd":
        raise ValueError("invalid MIDI file header")
    size, fmt, tracks, division = unpack_from(">IHHH", data, 4)
    if size < 6 or fmt not in (0, 1) or not 0 < tracks <= 256 or not division or (fmt == 0 and tracks != 1):
        raise ValueError("unsupported MIDI file format")
    position = size + 8
    timeline = []
    for _ in range(tracks):
        if data[position:position + 4] != b"MTrk" or position + 8 > len(data):
            raise ValueError("missing MIDI track")
        length = unpack_from(">I", data, position + 4)[0]
        end = position + 8 + length
        if end > len(data):
            raise ValueError("truncated MIDI track")
        for event in _track(memoryview(data)[position + 8:end]):
            if len(timeline) >= MAX_EVENTS:
                raise ValueError("too many MIDI events")
            timeline.append(event)
        position = end
    timeline.sort(key=lambda event: event[0])  # Stable order within each track at equal times.
    events, lead = initialization(initial)
    tempo = 500000
    fixed = bool(division & 0x8000)
    if fixed:
        fps = 256 - (division >> 8)
        ticks = division & 255
        if not ticks or fps not in (24, 25, 29, 30):
            raise ValueError("invalid MIDI SMPTE division")
        tempo = 1001000 if fps == 29 else 1000000
        divisor = (30000 if fps == 29 else fps) * ticks * 1000000
    else:
        divisor = division * 1000000
    last = elapsed = 0
    frame = lead
    for tick, status, a, b in timeline:
        elapsed += (tick - last) * tempo
        last = tick
        frame = lead + elapsed * RATE // divisor
        if frame > MAX_FRAMES:
            raise ValueError("MIDI duration exceeds the playback limit")
        if status >= 128:
            events.append((frame, status, a, b))
        elif not fixed and status == 0 and a:
            tempo = a
    if not frame:
        raise ValueError("MIDI file has no duration")
    return b"".join(_EVENT.pack(*event) for event in events), frame


@contextmanager
def _soundfont():
    from renpy.exports import open_file
    with open_file("python-packages/rpkrkr/assets/" + BANK_NAME, encoding=False) as stream:
        with ZipFile(stream) as archive:
            entry = archive.getinfo(BANK_MEMBER)
            if not 0 < entry.file_size <= MAX_BANK_BYTES:
                raise ValueError("MIDI SoundFont exceeds the playback limit")
            with archive.open(entry) as bank:
                yield bank


def _native_render(bank, events, frames):
    from ctypes import c_int, c_int16, c_void_p

    api = _native_library()
    fn = getattr(api.library, "rpkrkr_pcm_midi_render", None) if api is not None else None
    if fn is None:
        raise OSError("the native MIDI synthesizer is unavailable")
    fn.argtypes = [c_void_p, c_int, c_void_p, c_int, c_int, c_void_p]
    fn.restype = c_int
    samples = (c_int16 * (frames * 2))()
    if fn(bank, len(bank), events, len(events), frames, samples) != frames:
        raise OSError("could not synthesize the MIDI track")
    return bytes(samples)


def _web_render(bank, events, frames):
    import emscripten

    if not emscripten.run_script_int("typeof globalThis.rpkrkrAudioPCM === 'function' ? 1 : 0"):
        raise OSError("the Web MIDI synthesizer is unavailable")
    with TemporaryDirectory(prefix="rpkrkr-midi-") as directory:
        font, packet, output = (Path(directory) / name for name in ("bank.sf2", "events", "output.pcm"))
        with font.open("wb") as stream:
            copyfileobj(bank, stream, 1024 * 1024)
        packet.write_bytes(events)
        _WebAPI(emscripten).call("midi_render", str(font), str(packet), frames, str(output))
        return output.read_bytes()


def render_midi(data, initial=b""):
    events, frames = midi_packet(data, initial)
    with _soundfont() as bank:
        if sys.platform == "emscripten":
            pcm = _web_render(bank, events, frames)
        else:
            pcm = _native_render(bank.read(), events, frames)
    if len(pcm) != frames * 4:
        raise OSError("incomplete MIDI synthesizer output")
    with BytesIO() as output:
        with wave.open(output, "wb") as wav:
            wav.setparams((2, 2, RATE, frames, "NONE", "not compressed"))
            wav.writeframes(pcm)
        return output.getvalue()
