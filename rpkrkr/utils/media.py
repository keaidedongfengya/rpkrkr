"""Small container and KiriKiri sidecar readers for Ren'Py media playback."""

import re
import wave
from bisect import bisect_left
from dataclasses import dataclass

from .text import decode_text


@dataclass(frozen=True)
class AudioFormat:
    rate: int
    channels: int
    bits: int = 0
    samples: int = 0


def _ogg_samples(stream, serial):
    # A complete Ogg page fits into 27 bytes of header and at most 255 segments.
    try:
        stream.seek(0, 2)
        end = stream.tell()
        window = min(end, 27 + 255 + 255 * 255)
        stream.seek(end - window)
        data = stream.read(window)
    except (OSError, AttributeError):
        return 0
    offset = data.rfind(b"OggS\0")
    while offset >= 0:
        header = data[offset:offset + 27]
        if len(header) == 27 and header[5] & 4 and header[14:18] == serial:
            table_end = offset + 27 + header[26]
            if table_end <= len(data) and table_end + sum(data[offset + 27:table_end]) <= len(data):
                granule = int.from_bytes(header[6:14], "little", signed=True)
                return max(0, granule)
        offset = data.rfind(b"OggS\0", 0, offset)
    return 0


def read_audio_format(stream):
    header = stream.read(27)
    if header[:4] == b"RIFF" and header[8:12] == b"WAVE":
        stream.seek(0)
        try:
            with wave.open(stream, "rb") as wav:
                return AudioFormat(wav.getframerate(), wav.getnchannels(), wav.getsampwidth() * 8,
                                   wav.getnframes())
        except wave.Error:
            return None
    if len(header) == 27 and header.startswith(b"OggS\0"):
        table = stream.read(header[26])
        # A Vorbis or Opus identification packet starts on the first page.
        length = 0
        for size in table:
            length += size
            if size < 255:
                break
        packet = stream.read(min(length, 30))
        if len(packet) >= 16 and packet.startswith(b"\x01vorbis"):
            return AudioFormat(int.from_bytes(packet[12:16], "little"), packet[11],
                               samples=_ogg_samples(stream, header[14:18]))
        if len(packet) >= 19 and packet.startswith(b"OpusHead"):
            samples = _ogg_samples(stream, header[14:18]) - int.from_bytes(packet[10:12], "little")
            return AudioFormat(48000, packet[9], samples=max(0, samples))
    return None


@dataclass(frozen=True)
class WaveLink:
    source: int
    target: int
    smooth: bool = False
    condition: str = "no"
    flag: int = 0
    reference: int = 0

    @property
    def unconditional(self):
        return self.condition == "no" or self.flag == -1

    def matches(self, flags):
        if self.unconditional:
            return True
        value = flags[self.flag]
        reference = self.reference
        if self.condition == "eq":
            return value == reference
        if self.condition == "ne":
            return value != reference
        if self.condition == "gt":
            return value > reference
        if self.condition == "ge":
            return value >= reference
        if self.condition == "lt":
            return value < reference
        return value <= reference


@dataclass(frozen=True)
class WaveLoop:
    loop: tuple | None = None
    labels: tuple = ()
    links: tuple[WaveLink, ...] = ()

    @property
    def needs_link_player(self):
        return bool(self.links) and self.loop is None

    def labels_between(self, start, end):
        """Return labels in the half-open sample range used by krkrz."""
        first = bisect_left(self.labels, start, key=lambda label: label[0])
        last = bisect_left(self.labels, end, key=lambda label: label[0], lo=first)
        return self.labels[first:last]


_SLI_BLOCK = re.compile(r"(Link|Label)\s*\{((?:'[^']*'|[^{}'])*)\}", re.IGNORECASE)
_SLI_FIELD = re.compile(r"\s*([a-z]+)\s*=\s*(?:'([^']*)'|([^\s;]+))\s*(?:;|$)", re.IGNORECASE)
_SLI_CONDITION_ORDER = {name: rank for rank, name in enumerate(("no", "eq", "ne", "gt", "ge", "lt", "le"))}


def _read_wave_link(fields):
    source, target = int(fields["from"]), int(fields["to"])
    flag = int(fields.get("condvar", "0"))
    reference = int(fields.get("refvalue", "0"))
    condition = fields.get("condition", "no").lower()
    smooth = fields.get("smooth", "false").lower()
    if (not 0 <= source < 2**63 or not 0 <= target < 2**63
            or condition not in _SLI_CONDITION_ORDER or not -1 <= flag < 16
            or not -(2**31) <= reference < 2**31 or smooth not in ("true", "yes", "false", "no")):
        raise ValueError("Invalid SLI link")
    return WaveLink(source, target, smooth in ("true", "yes"), condition, flag, reference)


def read_wave_loop(raw):
    """Read SLI sample links and labels, including the simple Ren'Py loop when available."""
    try:
        source = decode_text(raw).text.lstrip()
    except UnicodeError:
        return WaveLoop()
    if source.startswith("#"):
        if not source.startswith("#2.00"):
            return WaveLoop()
        source = "\n".join(line for line in source.splitlines() if not line.lstrip().startswith("#"))
        links, labels = [], []
        position = 0
        try:
            for block in _SLI_BLOCK.finditer(source):
                if source[position:block.start()].strip():
                    return WaveLoop()
                position = block.end()
                raw_fields = block[2].strip()
                fields = {}
                offset = 0
                while offset < len(raw_fields):
                    match = _SLI_FIELD.match(raw_fields, offset)
                    if match is None:
                        return WaveLoop()
                    fields[match[1].lower()] = match[2] if match[2] is not None else match[3]
                    offset = match.end()
                if block[1].lower() == "label":
                    labels.append((int(fields["position"]), fields["name"]))
                else:
                    links.append(_read_wave_link(fields))
            if source[position:].strip():
                return WaveLoop()
            labels = tuple(sorted((label for label in labels if label[0] >= 0), key=lambda label: label[0]))
            # KiriKiri uses descending condition and flag index at one source position.
            links.sort(key=lambda link: (link.source, -_SLI_CONDITION_ORDER[link.condition], -link.flag))
        except (KeyError, ValueError):
            return WaveLoop()
    else:
        values = dict(re.findall(r"^\s*(LoopStart|LoopLength)\s*=\s*(\d+)\s*$", source, re.MULTILINE))
        if len(values) != 2:
            return WaveLoop()
        try:
            start = int(values["LoopStart"])
            end = start + int(values["LoopLength"])
        except ValueError:
            return WaveLoop()
        if not 0 <= start < end < 2**63:
            return WaveLoop()
        links = [WaveLink(end, start)]
        labels = ()

    loop = None
    if len(links) == 1:
        link = links[0]
        if link.unconditional and not link.smooth and link.target < link.source:
            loop = (link.target, link.source)
    return WaveLoop(loop, labels, tuple(links))


def read_simple_wave_loop(raw):
    """Return (start, end) in samples for one unconditional backward link."""
    return read_wave_loop(raw).loop


def _vint(stream, identifier=False):
    raw = stream.read(1)
    if not raw or not raw[0]:
        raise ValueError("Invalid EBML variable-length integer")
    width = 9 - raw[0].bit_length()
    if identifier and width > 4:
        raise ValueError("Invalid EBML element ID")
    tail = stream.read(width - 1)
    if len(tail) != width - 1:
        raise ValueError("Truncated EBML header")
    value = int.from_bytes(raw + tail, "big")
    if identifier:
        return value
    value ^= 1 << (7 * width)
    return None if value == (1 << (7 * width)) - 1 else value


def _elements(stream, limit):
    while stream.tell() < limit:
        identifier = _vint(stream, identifier=True)
        size = _vint(stream)
        offset = stream.tell()
        end = offset + size if size is not None else limit
        if end <= offset and size != 0:
            raise ValueError("Invalid EBML element size")
        yield identifier, size, end
        if end > limit:
            return
        stream.seek(end)


@dataclass(frozen=True)
class MovieFormat:
    width: int = 0
    height: int = 0
    frame_duration: int | None = None
    audio_tracks: int = 0
    video_tracks: int = 0


def _element_uint(stream, size, end, limit):
    if size is not None and 0 < size <= 8 and end <= limit:
        value = stream.read(size)
        if len(value) != size:
            raise ValueError("Truncated EBML integer")
        return int.from_bytes(value, "big")
    return None


def _webm_tracks(stream, limit):
    video_tracks = audio_tracks = width = height = 0
    duration = None
    for child, _, entry_end in _elements(stream, limit):
        if child != 0xAE or entry_end > limit:
            continue
        kind = entry_duration = None
        dimensions = {}
        for entry, size, end in _elements(stream, entry_end):
            if entry == 0x83:
                kind = _element_uint(stream, size, end, entry_end)
            elif entry == 0x23E383:
                entry_duration = _element_uint(stream, size, end, entry_end)
            elif entry == 0xE0 and end <= entry_end:
                for field, field_size, field_end in _elements(stream, end):
                    if field in (0xB0, 0xBA):
                        dimensions[field] = _element_uint(stream, field_size, field_end, end)
        if kind == 1:
            if not video_tracks:
                width = dimensions.get(0xB0) or 0
                height = dimensions.get(0xBA) or 0
                duration = entry_duration or None
            video_tracks += 1
        elif kind == 2:
            audio_tracks += 1
    return MovieFormat(width, height, duration, audio_tracks, video_tracks)


def read_webm_movie_format(stream):
    """Read track dimensions, timing and counts from Matroska/WebM metadata."""
    header_limit = 8 * 1024 * 1024
    header = iter(_elements(stream, header_limit))
    header_id, size, _ = next(header)
    if header_id != 0x1A45DFA3 or size is None:
        return None
    for identifier, _, segment_end in header:
        if identifier != 0x18538067:
            continue
        for element, _, tracks_end in _elements(stream, min(segment_end, header_limit)):
            if element == 0x1654AE6B and tracks_end <= min(segment_end, header_limit):
                return _webm_tracks(stream, tracks_end)
    return None


def read_webm_frame_duration(stream):
    """Read the first video track's declared frame duration in nanoseconds."""
    movie = read_webm_movie_format(stream)
    return movie.frame_duration if movie is not None else None


def _mpeg_program_tracks(header):
    if not header.startswith(b"\x00\x00\x01\xba"):
        return set(), {0xE0}
    audio_streams, video_streams = set(), set()
    start = 0
    while start + 6 <= len(header):
        if header[start:start + 3] != b"\x00\x00\x01":
            break
        code = header[start + 3]
        if code == 0xBA:
            version = header[start + 4]
            if version >> 4 == 2:
                start += 12
            elif version >> 6 == 1 and start + 14 <= len(header):
                start += 14 + (header[start + 13] & 7)
            else:
                break
            continue
        if code < 0xBB:
            break
        if 0xC0 <= code <= 0xDF:
            audio_streams.add(code)
        elif 0xE0 <= code <= 0xEF:
            video_streams.add(code)
        start += 6 + int.from_bytes(header[start + 4:start + 6], "big")
    return audio_streams, video_streams


def read_mpeg_movie_format(stream):
    """Read the initial MPEG video sequence header and program stream IDs."""
    header = stream.read(1024 * 1024)
    if not header.startswith((b"\x00\x00\x01\xba", b"\x00\x00\x01\xb3")):
        return None
    start = header.find(b"\x00\x00\x01\xb3")
    if start < 0 or start + 8 > len(header):
        return None
    width_byte, dimensions, height_byte, rate_byte = header[start + 4:start + 8]
    width = (width_byte << 4) | (dimensions >> 4)
    height = ((dimensions & 15) << 8) | height_byte
    if not width or not height:
        return None
    rates = (0, 24000 / 1001, 24, 25, 30000 / 1001, 30, 50, 60000 / 1001, 60)
    code = rate_byte & 15
    duration = round(1e9 / rates[code]) if 0 < code < len(rates) else None
    audio, video = _mpeg_program_tracks(header)
    return MovieFormat(width, height, duration, len(audio), len(video))
