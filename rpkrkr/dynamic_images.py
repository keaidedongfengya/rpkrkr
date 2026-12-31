"""Prepare reusable pixel data without running scenario or display code."""

from collections import Counter, OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, field
from threading import Event
from time import monotonic, perf_counter
from weakref import ref

from .plugin_cache import plugin_cache_allowed
from .tjs import stretch_prepare


_MIB = 1024 * 1024
_ENTRY_LIMIT = 12
_WEB_SLICE_SECONDS = 0.0004
_WEB_SLICE_STEPS = 64
_WEB_CHUNK = 64 * 1024


def _run_preparation(operation, width, height, pixels, cancel):
    started = perf_counter()
    result = operation(width, height, pixels, cancel=cancel)
    return result, round((perf_counter() - started) * 1_000_000)


class _CooperativeFuture:
    """Drive a pure-Python preparation generator in short main-loop slices."""

    def __init__(self, generator):
        self.generator = generator
        self.value = None
        self.error = None
        self._done = False
        self._cancelled = False

    def done(self):
        return self._done

    def cancelled(self):
        return self._cancelled

    def cancel(self):
        if self._done:
            return False
        self._cancelled = True
        self._done = True
        self.generator.close()
        self.generator = None
        return True

    def result(self):
        if not self._done:
            raise RuntimeError("Preparation is still running")
        if self.error is not None:
            raise self.error
        return self.value

    def advance(self, *, max_steps=8, budget=0.0015):
        if self._done:
            return
        deadline = perf_counter() + budget
        for _ in range(max_steps):
            try:
                next(self.generator)
            except StopIteration as result:
                self.value = result.value
                self._done = True
                self.generator = None
                return
            except Exception as error:
                self.error = error
                self._done = True
                self.generator = None
                return
            if perf_counter() >= deadline:
                return


@dataclass(frozen=True, slots=True)
class Atlas:
    width: int
    height: int
    columns: int
    rows: int

    @classmethod
    def for_rect(cls, width, height, rect):
        x, y, cell_width, cell_height = rect
        if (min(cell_width, cell_height) < 8 or x < 0 or y < 0
                or x + cell_width > width or y + cell_height > height
                or x % cell_width or y % cell_height
                or width % cell_width or height % cell_height):
            return None
        columns, rows = width // cell_width, height // cell_height
        if not 2 <= columns * rows <= 16:
            return None
        return cls(cell_width, cell_height, columns, rows)

    def index(self, x, y):
        return y // self.height * self.columns + x // self.width

    def reservation(self):
        size = self.width * self.height * 4
        # Input, all packed cells and temporary slices for one cell.
        return 2 * self.columns * self.rows * size + size + 64 * self.height + 4096

    def prepare(self, width, height, rgba, *, cancel):
        steps = self.prepare_steps(width, height, rgba, cancel=cancel)
        try:
            while True:
                next(steps)
        except StopIteration as result:
            return result.value

    def prepare_steps(self, width, height, rgba, *, cancel, readonly=False):
        if (width, height) != (self.width * self.columns, self.height * self.rows):
            return
        pitch = width * 4
        row_bytes = self.width * 4
        frames = [bytearray() for _ in range(self.columns * self.rows)]
        for cell_row in range(self.rows):
            for row in range(self.height):
                source_row = (cell_row * self.height + row) * pitch
                for column in range(self.columns):
                    frame = frames[cell_row * self.columns + column]
                    cell_start = source_row + column * row_bytes
                    for offset in range(0, row_bytes, _WEB_CHUNK):
                        if cancel():
                            return
                        frame.extend(rgba[cell_start + offset:cell_start + min(offset + _WEB_CHUNK, row_bytes)])
                        yield
        for index, frame in enumerate(frames):
            if cancel():
                return
            frames[index] = memoryview(frame).toreadonly() if readonly else bytes(frame)
            yield
        return tuple(frames)


@dataclass(slots=True)
class _Work:
    source: object
    width: int
    height: int
    reservation: int
    atlas: Atlas | None = None
    requested: set = field(default_factory=set)
    pixels: bytes | None = None
    snapshot_complete: bool = False
    result: object = None
    retry_at: float = 0.0

    @property
    def kind(self):
        return "atlas" if self.atlas is not None else "stretch"


class DynamicImagePreparation:
    """One worker, with source snapshots and exact byte checks on use."""

    def __init__(self, *, mobile=False, submit=None, cooperative=False, schedule=None, epoch=None):
        self.byte_limit = (10 if mobile else 24) * _MIB
        self.total_limit = (64 if mobile else 192) * _MIB
        self.entries = OrderedDict()
        self.inflight = None
        self.executor = None
        self.submit = submit
        self.cooperative = cooperative
        self.schedule = schedule
        self.epoch = epoch
        self.current_epoch = object()
        self.stats = Counter()

    @property
    def busy(self):
        return self.inflight is not None and not self.inflight[-1].done()

    @property
    def retained_bytes(self):
        total = sum(entry.reservation for entry in self.entries.values() if entry.pixels is not None)
        if self.inflight is not None:
            key, entry, _, _ = self.inflight
            if self.entries.get(key) is not entry or entry.pixels is None:
                total += entry.reservation
        return total

    def snapshot(self):
        return {**self.stats, "retained_bytes": self.retained_bytes, "byte_limit": self.byte_limit,
                "entries": len(self.entries), "inflight": self.inflight is not None}

    def _remove(self, key):
        entry = self.entries.pop(key)
        if self.inflight is not None and self.inflight[1] is entry:
            _, _, cancelled, future = self.inflight
            cancelled.set()
            try:
                future.cancel()
            except Exception:
                pass
            if future.done():
                self.inflight = None
                self.stats[entry.kind + "_cancelled"] += 1
        return entry

    def reset(self):
        for key in tuple(self.entries):
            self._remove(key)
        self._collect()

    def _sync(self):
        if self.epoch is not None:
            try:
                epoch = self.epoch()
            except Exception:
                self.reset()
                return
            if epoch != self.current_epoch:
                self.reset()
                self.current_epoch = epoch

    def close(self):
        self.reset()
        if self.executor is not None:
            self.executor.shutdown(wait=False, cancel_futures=True)
            self.executor = None

    def _collect(self):
        if self.inflight is None:
            return
        key, entry, cancelled, future = self.inflight
        if not future.done():
            return
        self.inflight = None
        if self.entries.get(key) is not entry or cancelled.is_set():
            self.stats[entry.kind + "_cancelled"] += 1
            return
        if entry.source() is None:
            self._remove(key)
            self.stats[entry.kind + "_cancelled"] += 1
            return
        if self.schedule is not None and future.cancelled():
            # Ren'Py cancels cooperative tasks when its interaction restarts.
            entry.pixels = None
            entry.snapshot_complete = False
            self.stats[entry.kind + "_cancelled"] += 1
            return
        try:
            entry.result, elapsed = future.result()
        except Exception:
            entry.result = None
        if entry.result is None:
            self._remove(key)
            self.stats[entry.kind + "_discarded"] += 1
        else:
            self.stats[entry.kind + "_prepared"] += 1
            self.stats[entry.kind + "_prepare_us"] += elapsed

    def _find(self, key, source):
        entry = self.entries.get(key)
        if entry is None:
            return None
        if (entry.source() is not source or (entry.width, entry.height) != (source.width, source.height)
                or (entry.snapshot_complete and entry.pixels != source.data)):
            self._remove(key)
            self.stats[entry.kind + "_invalidated"] += 1
            return None
        self.entries.move_to_end(key)
        return entry

    def _offer(self, key, source, reservation, atlas=None):
        if not 0 < reservation <= self.byte_limit:
            return None
        if self.schedule is not None:
            size = source.width * source.height * 4
            # A growing bytearray may briefly retain both allocations. Include
            # growth slack and the current chunk for source and atlas buffers.
            reservation += size + (size >> 2) + 2 * _WEB_CHUNK
            if reservation > self.byte_limit:
                return None
        if len(self.entries) >= _ENTRY_LIMIT:
            self._remove(next(iter(self.entries)))
        entry = _Work(ref(source), source.width, source.height, reservation, atlas)
        self.entries[key] = entry
        self.stats[entry.kind + "_queued"] += 1
        return entry

    def prepare_stretch(self, source):
        if not plugin_cache_allowed():
            return
        self._sync()
        key = ("stretch", id(source))
        if self._find(key, source) is None:
            self._offer(key, source, stretch_prepare.source_reservation(source.width, source.height))

    def stretch_source(self, source):
        if not plugin_cache_allowed():
            return None
        self._sync()
        self._collect()
        entry = self._find(("stretch", id(source)), source)
        if entry is None or entry.result is None:
            return None
        self.stats["stretch_ready_requests"] += 1
        return entry.result

    def prepare_atlas(self, source, cell_width, cell_height):
        if not plugin_cache_allowed():
            return
        atlas = Atlas.for_rect(source.width, source.height, (0, 0, cell_width, cell_height))
        if atlas is None:
            return
        self._sync()
        key = ("atlas", id(source), atlas)
        if self._find(key, source) is None and self._offer(key, source, atlas.reservation(), atlas) is not None:
            self.stats["atlas_load_candidates"] += 1

    def copy_atlas(self, source, rect):
        if not plugin_cache_allowed():
            return None
        atlas = Atlas.for_rect(source.width, source.height, rect)
        if atlas is None:
            return None
        self._sync()
        self._collect()
        key = ("atlas", id(source), atlas)
        entry = self._find(key, source)
        if entry is None:
            entry = self._offer(key, source, atlas.reservation(), atlas)
            if entry is None:
                return None
        index = atlas.index(*rect[:2])
        first_use = index not in entry.requested
        entry.requested.add(index)
        if entry.result is None:
            self.stats["atlas_misses"] += 1
            return None
        self.stats["atlas_hits"] += 1
        self.stats["atlas_first_use_hits"] += first_use
        return entry.result[index]

    def advance(self, can_prepare, estimated_bytes):
        self._sync()
        if not can_prepare and self.schedule is not None and self.inflight is not None:
            key, entry, _, _ = self.inflight
            if self.entries.get(key) is entry:
                self._remove(key)
        self._collect()
        for key, entry in tuple(self.entries.items()):
            if entry.source() is None:
                self._remove(key)
        if can_prepare and self.cooperative and self.schedule is None and self.inflight is not None:
            self.inflight[-1].advance()
            self._collect()
        if not can_prepare or self.inflight is not None:
            return
        now = monotonic()
        for key, entry in self.entries.items():
            if entry.pixels is None and entry.retry_at <= now:
                self._start(key, entry, estimated_bytes)
                return

    def _start(self, key, entry, estimated_bytes):
        source = entry.source()
        if (source is None or (source.width, source.height) != (entry.width, entry.height)
                or type(source.data) is not bytearray or len(source.data) != entry.width * entry.height * 4):
            self._remove(key)
            return
        while self.retained_bytes + entry.reservation > self.byte_limit:
            old = next(old for old, item in self.entries.items() if item.pixels is not None)
            self._remove(old)
            self.stats["evicted"] += 1
        if not 0 <= estimated_bytes() <= self.total_limit - entry.reservation:
            entry.retry_at = monotonic() + 1
            self.stats["budget_drops"] += 1
            return
        cancellation = Event()
        if self.schedule is not None:
            task = self._run_web_slices(entry, cancellation)
            try:
                future = self.schedule(task)
            except Exception:
                task.close()
                self._remove(key)
                return
        elif self.cooperative:
            future = _CooperativeFuture(self._prepare_cooperatively(entry, cancellation))
        else:
            submit = self.submit
            if submit is None:
                if self.executor is None:
                    self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="krkr-dynamic-images")
                submit = self.executor.submit
            started = perf_counter()
            entry.pixels = bytes(source.data)
            entry.snapshot_complete = True
            self.stats[entry.kind + "_snapshot_us"] += round((perf_counter() - started) * 1_000_000)
            operation = entry.atlas.prepare if entry.atlas is not None else stretch_prepare.prepare_source
            future = submit(_run_preparation, operation, entry.width, entry.height, entry.pixels, cancellation.is_set)
        self.inflight = key, entry, cancellation, future
        self.stats[entry.kind + "_submitted"] += 1
        self.stats["peak_bytes"] = max(self.stats["peak_bytes"], self.retained_bytes)

    def _run_web_slices(self, entry, cancellation):
        elapsed = 0
        try:
            with closing(self._prepare_cooperatively(entry, cancellation)) as steps:
                while not cancellation.is_set():
                    if entry.source() is None or (self.epoch is not None and self.epoch() != self.current_epoch):
                        return None, 0
                    started = perf_counter()
                    deadline = started + _WEB_SLICE_SECONDS
                    try:
                        for _ in range(_WEB_SLICE_STEPS):
                            next(steps)
                            if perf_counter() >= deadline:
                                break
                    except StopIteration as result:
                        return result.value[0], elapsed + round((perf_counter() - started) * 1_000_000)
                    elapsed += round((perf_counter() - started) * 1_000_000)
                    yield
        except Exception:
            pass
        return None, 0

    def _prepare_cooperatively(self, entry, cancellation):
        started = perf_counter()
        snapshot_started = started
        entry.pixels = bytearray()
        source = entry.source()
        if source is None:
            return None, 0
        source_data = source.data
        del source
        for offset in range(0, len(source_data), _WEB_CHUNK):
            if cancellation.is_set():
                return None, 0
            if len(source_data) != entry.width * entry.height * 4:
                return None, 0
            entry.pixels.extend(source_data[offset:offset + _WEB_CHUNK])
            yield
        entry.snapshot_complete = True
        self.stats[entry.kind + "_snapshot_us"] += round((perf_counter() - snapshot_started) * 1_000_000)
        if cancellation.is_set():
            return None, 0
        if entry.atlas is None:
            steps = stretch_prepare.prepare_source_steps(entry.width, entry.height, entry.pixels,
                                                         cancel=cancellation.is_set)
        else:
            steps = entry.atlas.prepare_steps(entry.width, entry.height, entry.pixels,
                                             cancel=cancellation.is_set, readonly=self.schedule is not None)
        try:
            while True:
                if cancellation.is_set():
                    return None, 0
                next(steps)
                yield
        except StopIteration as result:
            return result.value, round((perf_counter() - started) * 1_000_000)
