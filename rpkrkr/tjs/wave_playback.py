"""Queue SLI-rendered PCM through Ren'Py and map play time to source samples."""

from array import array
from collections import deque
from dataclasses import dataclass
from itertools import count

from .wave_loop import WaveBlock, WaveLinkCursor, wave_flag_edit
from .wave_pcm import WavePCM


_block_ids = count(1)


@dataclass(slots=True)
class _QueuedBlock:
    filename: str
    pcm: WaveBlock
    next_label: int = 0
    playhead: int = 0

    def collect_labels(self, through):
        names = []
        labels = self.pcm.labels
        while self.next_label < len(labels) and labels[self.next_label][0] <= through:
            names.append(labels[self.next_label][1])
            self.next_label += 1
        self.playhead = max(self.playhead, through)
        return names


class LinkedWavePlayback:
    """A small playback queue. Script callbacks run on the host's main thread."""

    def __init__(self, pcm, metadata, *, scale=1.0, owns_pcm=True):
        self.cursor = WaveLinkCursor(pcm, metadata, scale=scale)
        self.rate = pcm.rate
        self.channels = pcm.channels
        self.block_frames = max(1, min(self.rate // 4, 16384))
        self.pcm = pcm
        self.owns_pcm = owns_pcm
        self.pending = deque()
        self.previous = None
        self.position = 0
        self.started = False

    def close(self):
        self.pending.clear()
        self.previous = None
        pcm, self.pcm = self.pcm, None
        if self.owns_pcm and (close := getattr(pcm, "close", None)) is not None:
            close()

    def _next_file(self, flags, looping):
        from renpy.audio.audio import AudioData

        if self.cursor.ended:
            return None
        flags = list(flags)
        # Expressions in already queued audio affect subsequent decoding, even
        # if their playback callbacks have not been delivered to the script yet.
        for queued in self.pending:
            for _, label in queued.pcm.labels[queued.next_label:]:
                if label.startswith(":") and (edit := wave_flag_edit(label, flags.__getitem__)):
                    index, value = edit
                    flags[index] = value
        block = self.cursor.render(self.block_frames, flags, looping=looping)
        if not block.frames:
            return None
        # A distinct, valid zero-time spec identifies each block. The basename
        # stays fixed so Ren'Py's persistent seen-audio list cannot grow per block.
        filename = f"<from 0e{next(_block_ids)}>rpkrkr-sli.wav"
        wav = WavePCM(self.rate, self.channels, block.samples).wav()
        data = AudioData(wav, filename)
        self.pending.append(_QueuedBlock(filename, block))
        return data

    def start(self, music, channel, sample, flags, looping):
        self.cursor.seek(sample)
        self.pending.clear()
        self.previous = None
        self.position = self.cursor.position
        self.started = False
        files = self._prefill(flags, looping)
        if not files:
            music.stop(channel=channel, fadeout=0)
            return False
        music.play(files, channel=channel, loop=False, fadeout=0, synchro_start=False, tight=True)
        return True

    def _prefill(self, flags, looping):
        files = []
        while len(self.pending) < 2:
            data = self._next_file(flags, looping)
            if data is None:
                break
            files.append(data)
        return files

    def refill(self, music, channel, flags, looping):
        if files := self._prefill(flags, looping):
            music.queue(files, channel=channel, loop=False, clear_queue=False, tight=True)

    def _locate(self, playing, seconds):
        for i, queued in enumerate(self.pending):
            if queued.filename == playing:
                sample = queued.playhead if seconds is None else round(max(0.0, seconds) * self.rate)
                return i, max(queued.playhead, min(sample, queued.pcm.frames))
        if seconds is None and self.pending and self.started:
            return 0, self.pending[0].playhead
        return None

    def source_position(self, playing, seconds):
        found = self._locate(playing, seconds)
        if found is None:
            return self.position
        index, frame = found
        return self.pending[index].pcm.source_at(frame)

    def advance(self, playing, seconds, *, ended=False):
        names = []
        current = self._locate(playing, seconds)
        if ended:
            finished = len(self.pending)
        elif current is not None and playing is not None:
            finished = current[0]
            self.started = True
        else:
            return names

        for _ in range(finished):
            self.previous = queued = self.pending.popleft()
            names.extend(queued.collect_labels(queued.pcm.frames))
            self.position = queued.pcm.end_source
        if not ended and seconds is not None:
            queued = self.pending[0]
            frame = current[1]
            names.extend(queued.collect_labels(frame))
            self.position = queued.pcm.source_at(frame)
        return names

    def vis_samples(self, playing, seconds, ahead, count, channels):
        found = self._locate(playing, seconds)
        out = array("h")
        if found is None or channels not in (1, self.channels):
            return out
        index, frame = found
        blocks = list(self.pending)
        if self.previous is not None:
            blocks.insert(0, self.previous)
            index += 1
        start = sum(block.pcm.frames for block in blocks[:index]) + frame + ahead
        if start < 0:
            return out
        ch = self.channels
        for block in blocks:
            if start >= block.pcm.frames:
                start -= block.pcm.frames
                continue
            take = min(count, block.pcm.frames - start)
            out.extend(block.pcm.samples[start * ch:(start + take) * ch])
            count -= take
            if count <= 0:
                break
            start = 0
        if channels == 1 and ch != 1:
            return array("h", (int(sum(out[i:i + ch]) / ch) for i in range(0, len(out), ch)))
        return out
