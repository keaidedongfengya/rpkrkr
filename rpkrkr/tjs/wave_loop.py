"""Render KiriKiri SLI links as bounded PCM blocks with source positions."""

from array import array
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, replace
import re


_FLAG_LABEL = re.compile(r"^:\s*\[\s*(\d+)\s*\]\s*(\+\+|--|\+=|-=|=)\s*"
                         r"(?:\[\s*(\d+)\s*\]|([+-]?\d+))?\s*\Z")


def wave_flag_edit(label, get):
    """Return a flag update for an SLI label without running a TJS callback."""
    match = _FLAG_LABEL.match(label)
    if match is None:
        return None
    try:
        index, op, reference, literal = match.groups()
        index = int(index)
        reference = int(reference) if reference is not None else None
        if index >= 16 or (reference is not None and reference >= 16):
            return None
        current = get(index)
        if op == "++" or op == "--":
            value = current + (1 if op == "++" else -1)
        elif reference is not None or literal is not None:
            operand = get(reference) if reference is not None else int(literal)
            value = {"=": operand, "+=": current + operand, "-=": current - operand}[op]
        else:
            return None
    except ValueError:
        return None
    return index, max(0, min(9999, value))


@dataclass(slots=True)
class WaveBlock:
    samples: array
    frames: int
    # (output frame, source frame) at the start of each continuous span.
    spans: list[tuple[int, int]]
    labels: list[tuple[int, str]]
    end_source: int

    def source_at(self, frame):
        if frame >= self.frames or not self.spans:
            return self.end_source
        frame = max(0, frame)
        offset, source = self.spans[bisect_right(self.spans, frame, key=lambda span: span[0]) - 1]
        return source + frame - offset


@dataclass(slots=True)
class _SmoothLink:
    target: int
    before: int
    frames: int
    samples: array
    cursor: int = 0


class WaveLinkCursor:
    """Follow SLI rules against a seekable PCM source and a snapshot of its flags."""

    def __init__(self, pcm, metadata, *, scale=1.0):
        self.pcm = pcm
        self.rate = pcm.rate
        self.channels = pcm.channels
        self.half_fade = self.rate * 25 // 1000
        self.links = tuple(replace(link, source=round(link.source * scale), target=round(link.target * scale))
                           for link in metadata.links) if scale != 1 else metadata.links
        self.link_positions = tuple(link.source for link in self.links)
        self.labels = (tuple((round(position * scale), label) for position, label in metadata.labels)
                       if scale != 1 else metadata.labels)
        self.flag_labels = tuple((position, label) for position, label in self.labels if label.startswith(":"))
        self.seek(0)

    def seek(self, frame):
        frames = self.pcm.frames
        self.position = min(max(0, frame), frames) if frames >= 0 else max(0, frame)
        self.smooth = None
        self.ended = False

    def _next_link(self, flags, end):
        first = bisect_left(self.link_positions, self.position)
        frames = self.pcm.frames
        if frames >= 0:
            end = min(end, frames)
        if first == len(self.links) or self.link_positions[first] > end:
            return None

        # A smooth link can start mixing before a flag label is reached.
        # Predict the labels up to the jump so that the mix uses its destination.
        projected = flags
        label_index = bisect_left(self.flag_labels, self.position, key=lambda label: label[0])
        for index in range(first, len(self.links)):
            link = self.links[index]
            if link.source > end:
                break
            while label_index < len(self.flag_labels):
                position, label = self.flag_labels[label_index]
                if position >= link.source:
                    break
                if (edit := wave_flag_edit(label, projected.__getitem__)) is not None:
                    if projected is flags:
                        projected = flags.copy()
                    flag_index, value = edit
                    projected[flag_index] = value
                label_index += 1
            if (frames < 0 or link.target <= frames) and link.matches(projected):
                return link

    def _begin_smooth(self, link):
        before = link.source - self.position
        after = self.half_fade
        total = self.pcm.frames
        if total >= 0:
            after = min(after, total - link.source, total - link.target)
        next_target = bisect_left(self.link_positions, link.target)
        if next_target < len(self.link_positions):
            after = min(after, self.link_positions[next_target] - link.target)

        count = before + after
        left = self.pcm.read_samples(self.position, count, self.channels)
        right = self.pcm.read_samples(link.target - before, count, self.channels)
        frames = min(len(left), len(right)) // self.channels
        if frames < before:
            return
        after = frames - before
        mixed = array("h")
        # The first half blends up to 50%, the second half from 50% to 100%.
        for first, count, base in ((0, before, 0), (before, after, 1 << 31)):
            if not count:
                continue
            step = (1 << 31) // count
            for index in range(count):
                weight = base + index * step
                offset = (first + index) * self.channels
                for sample in range(offset, offset + self.channels):
                    mixed.append((left[sample] * ((1 << 32) - weight) + right[sample] * weight) >> 32)
        self.smooth = _SmoothLink(link.target, before, frames, mixed)

    def render(self, count, flags, *, looping=False):
        flags = list(flags)
        data, spans, events = array("h"), [], []
        jumps = 0
        written = 0
        ch = self.channels
        labels = self.labels

        def append(samples):
            nonlocal written, jumps
            frames = len(samples) // ch
            if frames <= 0:
                return
            start = self.position
            end = start + frames
            if not spans or spans[-1][1] + written - spans[-1][0] != start:
                spans.append((written, start))
            label_index = bisect_left(labels, start, key=lambda item: item[0])
            for i in range(label_index, len(labels)):
                position, name = labels[i]
                if position >= end:
                    break
                events.append((written + position - start, name))
                if name.startswith(":") and (edit := wave_flag_edit(name, flags.__getitem__)):
                    index, value = edit
                    flags[index] = value
            data.extend(samples)
            self.position = end
            written += frames
            jumps = 0

        while written < count and not self.ended:
            if (blend := self.smooth) is not None:
                boundary = blend.before if blend.cursor < blend.before else blend.frames
                take = min(count - written, boundary - blend.cursor)
                offset = blend.cursor * ch
                append(blend.samples[offset:offset + take * ch])
                blend.cursor += take
                if blend.cursor == blend.before:
                    self.position = blend.target
                if blend.cursor == blend.frames:
                    self.smooth = None
                continue

            take = count - written
            link = self._next_link(flags, self.position + take + self.half_fade)
            if link is not None and link.source == self.position:
                # A chain of jumps that emits no samples must stop.
                jumps += 1
                if jumps >= 10:
                    self.ended = True
                else:
                    self.position = link.target
                continue

            if link is not None:
                next_position = link.source
                if link.smooth:
                    before = min(self.half_fade, link.source, link.target)
                    fade_start = link.source - before
                    if self.position >= fade_start:
                        self._begin_smooth(link)
                        if self.smooth is not None:
                            continue
                    else:
                        next_position = fade_start
                take = min(take, next_position - self.position)

            samples = self.pcm.read_samples(self.position, take, ch)
            append(samples)
            if len(samples) < take * ch:
                if looping and self.position:
                    self.position = 0
                else:
                    self.ended = True

        return WaveBlock(data, written, spans, events, self.position)
