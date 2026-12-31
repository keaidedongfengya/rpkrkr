"""Prepare the next stock image in a sequence observed in real GUI callbacks."""

import io
import os
from collections import Counter, OrderedDict
from contextlib import closing
from dataclasses import dataclass, field, replace
from threading import current_thread, main_thread
from time import monotonic, perf_counter
from weakref import ref

from .plugin_cache import plugin_cache_allowed
from .prefetch import _MIB, _RASTER, _prepare, _prepare_stream
from .tjs.image_source import ImageSource, NativeImageSource, PackedImageSource, image_source, native_image_source


_STREAM_LIMIT = 16
_TRANSITION_LIMIT = 12
_READY_SECONDS = 2
_WEB_CHUNK = 64 * 1024


def _relative_name(name):
    return (isinstance(name, str) and 0 < len(name) <= 512
            and not any(ord(char) < 32 or char in ':<>?*\\@"|' for char in name)
            and all(part and part == part.rstrip(" .") for part in name.split("/")))


def _stock_name(name):
    return (_relative_name(name) and name.startswith("krkr/")
            and os.path.splitext(name.lower())[1] in _RASTER)


@dataclass(frozen=True, slots=True)
class _Image:
    filename: str
    source: object


@dataclass(slots=True)
class _Stream:
    layer: object
    previous: _Image | None = None
    successors: OrderedDict = field(default_factory=OrderedDict)

    def observe(self, image):
        previous = self.previous
        self.previous = image
        if previous is not None:
            successor, count = self.successors.pop(previous, (None, 0))
            self.successors[previous] = image, min(2, count + 1) if successor == image else 1
            if len(self.successors) > _TRANSITION_LIMIT:
                self.successors.popitem(last=False)
        successor, count = self.successors.get(image, (None, 0))
        if count == 2 and successor.filename != image.filename:
            return successor
        return None


@dataclass(slots=True)
class _Call:
    token: tuple
    layer: object = None
    image: _Image | None = None
    epoch: object = None
    loading: bool = False
    seen: bool = False
    dirty: bool = False


@dataclass(slots=True)
class _Candidate:
    token: tuple
    layer: object
    image: _Image
    expires: float
    ready: object = None
    size: int = 0
    native: bool = False


class CallbackImagePrediction:
    """One prediction, separated by live registration, route, layer and source."""

    def __init__(self, renpy, backend, epoch, submit, *, mobile=False, schedule=None):
        self.renpy = renpy
        self.backend = backend
        self.epoch = epoch
        self.submit = submit
        self.schedule = schedule
        self.file_limit = (1 if mobile else 2) * _MIB
        self.surface_limit = (1 if mobile else 4) * _MIB
        self.total_limit = (64 if mobile else 192) * _MIB
        self.reserve = 2 * self.file_limit + 3 * self.surface_limit
        self.streams = OrderedDict()
        self.current_epoch = object()
        self.active = None
        self.candidate = None
        self.inflight = None
        self.can_prepare = False
        self.stats = Counter()

    @property
    def busy(self):
        return self.inflight is not None and not self.inflight[1].done()

    @property
    def retained_bytes(self):
        # Counts both versioned paths in each transition pessimistically.
        history = sum(12 * 1024 + len(stream.successors) * 24 * 1024
                      for stream in self.streams.values())
        ready = self.candidate.size if self.candidate is not None else 0
        return history + ready + (self.inflight[3] if self.inflight is not None else 0)

    def snapshot(self):
        return {**self.stats, "streams": len(self.streams), "retained_bytes": self.retained_bytes,
                "inflight": self.inflight is not None}

    def _drop(self):
        candidate = self.candidate
        self.candidate = None
        if self.inflight is not None and self.inflight[0] is candidate:
            future = self.inflight[1]
            try:
                future.cancel()
            except Exception:
                pass
            if future.done():
                self.inflight = None
                self.stats["cancelled"] += 1

    def reset(self, *, preserve_active=False):
        self.streams.clear()
        self.can_prepare = False
        if self.active is not None and not preserve_active:
            self.active.dirty = True
        self._drop()
        self._collect()

    def invalidate(self, token):
        self.streams.pop(token, None)
        if self.candidate is not None and self.candidate.token == token:
            self._drop()
        if self.active is not None and self.active.token == token:
            self.active.dirty = True

    def _sync(self, *, preserve_active=False):
        epoch = self.epoch()
        if epoch != self.current_epoch:
            self.current_epoch = epoch
            self.reset(preserve_active=preserve_active)
        if self.candidate is not None:
            layer = self.candidate.layer()
            if layer is None or layer.invalid or self.candidate.expires <= monotonic():
                self._drop()
        return epoch

    def run(self, token, call, *args):
        """Wrap a callback at its actual native dispatch point."""
        if current_thread() is not main_thread():
            return call(*args)
        if not plugin_cache_allowed():
            if self.active is not None:
                self.invalidate(self.active.token)
            self.invalidate(token)
            return call(*args)
        if self.active is not None:
            self.active.dirty = True
            self.invalidate(token)
            return call(*args)
        active = _Call(token)
        self.active = active
        try:
            result = call(*args)
        except BaseException:
            self.invalidate(token)
            raise
        finally:
            self.active = None
        try:
            if active.dirty:
                self.invalidate(token)
            elif active.image is not None:
                if active.epoch == self._sync():
                    self._complete(active)
                else:
                    self.invalidate(token)
        except Exception:
            self.invalidate(token)
        return result

    def _source(self, filename, source_hint=None):
        source = image_source(self.renpy, filename) if source_hint is None else source_hint
        if (isinstance(source, ImageSource) and len(source.path) <= 2048
                and 0 < source.size <= self.file_limit):
            return source
        if source is None:
            return native_image_source(self.renpy, filename, file_limit=self.file_limit)
        return None

    def _worker_source(self, source):
        if isinstance(source, NativeImageSource):
            if source.identity[0] == "apk":
                return source.packed
            source = source.packed
        if not isinstance(source, (ImageSource, PackedImageSource)):
            return None
        game = self.renpy.config.gamedir
        if game:
            root = os.path.normcase(os.path.realpath(game))
            physical = os.path.realpath(source.path)
            normalized = os.path.normcase(physical)
            try:
                inside_game = os.path.commonpath((root, normalized)) == root
            except ValueError:
                return None
            if normalized != root and inside_game:
                # Use the verified physical path even if the original alias changes.
                return replace(source, path=physical)
        return None

    def observe(self, layer, storage, path, *, source_hint=None):
        """Observe the path chosen by the original, synchronous layer load."""
        active = self.active
        if active is None or active.dirty or current_thread() is not main_thread():
            return
        if not plugin_cache_allowed():
            self.invalidate(active.token)
            return
        if active.seen:
            self.invalidate(active.token)
            return
        active.seen = True
        try:
            if not (_relative_name(storage) and _stock_name(path)):
                self.invalidate(active.token)
                return
            active.epoch = self._sync(preserve_active=True)
            source = self._source(path, source_hint)
            if source is None:
                self.invalidate(active.token)
                return
            active.layer = ref(layer)
            active.image = _Image(path, source)
            active.loading = True
            candidate = self.candidate
            if (candidate is not None and candidate.token == active.token
                    and (candidate.layer != active.layer or candidate.image != active.image)):
                self.stats["mismatches"] += 1
                self._drop()
        except Exception:
            self.invalidate(active.token)

    def finish_observation(self):
        if self.active is not None:
            self.active.loading = False

    def _complete(self, active):
        stream = self.streams.pop(active.token, None)
        if stream is None or stream.layer != active.layer:
            stream = _Stream(active.layer)
        self.streams[active.token] = stream
        if len(self.streams) > _STREAM_LIMIT:
            self.invalidate(next(iter(self.streams)))
        successor = stream.observe(active.image)
        if self.candidate is not None and self.candidate.token == active.token:
            self._drop()
        if successor is not None and self.candidate is None:
            self.candidate = _Candidate(active.token, active.layer, successor, monotonic() + _READY_SECONDS)
            self.stats["offered"] += 1

    def _collect(self):
        if self.inflight is None or not self.inflight[1].done():
            return
        candidate, future, kind, reservation = self.inflight
        self.inflight = None
        if self.candidate is not candidate or future.cancelled():
            self.stats["cancelled"] += 1
            return
        image = candidate.image
        try:
            surface, size, elapsed = future.result()
            if surface is not None and self._source(image.filename) == image.source:
                width, height = surface.get_size()
                candidate.ready = surface
                candidate.size = size + 16 * (width + height) + 1024
                candidate.native = kind == "native"
                self.stats["prepared"] += 1
                if candidate.native:
                    self.stats["native_prepared"] += 1
                self.stats["prepare_us"] += round(elapsed * 1_000_000)
                return
        except Exception:
            pass
        self.stats["discarded"] += 1
        self._drop()

    def advance(self, can_prepare, estimated_bytes):
        if current_thread() is not main_thread():
            return
        if not self.streams and self.candidate is None and self.inflight is None:
            return
        self._sync()
        self.can_prepare = can_prepare
        if not can_prepare and self.inflight is not None and self.inflight[2] == "native":
            self._drop()
        self._collect()
        for token, stream in tuple(self.streams.items()):
            layer = stream.layer()
            if layer is None or layer.invalid:
                self.invalidate(token)
        candidate = self.candidate
        if not can_prepare or self.inflight is not None or candidate is None or candidate.ready is not None:
            return
        image = candidate.image
        try:
            factory = getattr(self.backend, "runtime_image_factory", None) or self.renpy.display.im.Image
            cached_entry = self.renpy.display.im.cache.cache.get(factory(image.filename))
            if (image.filename in self.backend._decoded_images
                    or getattr(cached_entry, "surf", None) is not None):
                self.stats["already_cached"] += 1
            elif self._source(image.filename) != image.source:
                self.stats["discarded"] += 1
            elif (source := self._worker_source(image.source)) is None:
                remote = isinstance(image.source, NativeImageSource) and image.source.identity[0] == "remote"
                self.stats["remote_not_ready" if remote else "outside_game"] += 1
            elif not 0 <= (used := estimated_bytes()) <= self.total_limit - self.reserve:
                self.stats["budget_drops"] += 1
            else:
                if self.schedule is not None:
                    task = self._prepare_web(candidate, source)
                    try:
                        future = self.schedule(task)
                    except Exception:
                        task.close()
                        raise
                    kind = "native"
                    self.stats["native_submitted"] += 1
                else:
                    future = self.submit(_prepare, self.renpy, image.filename, source,
                                         self.surface_limit, max_padded_bytes=2 * self.surface_limit)
                    kind = "pixels"
                self.inflight = candidate, future, kind, self.reserve
                self.stats["submitted"] += 1
                self.stats["peak_estimate_bytes"] = max(self.stats["peak_estimate_bytes"], used + self.reserve)
                return
        except Exception:
            self.stats["discarded"] += 1
        self._drop()

    def _prepare_web(self, candidate, source):
        """Read bounded slices and decode once through Ren'Py's idle task runner."""
        try:
            with io.BytesIO() as stream, closing(source.read_steps(_WEB_CHUNK)) as chunks:
                while (self.can_prepare and self.candidate is candidate
                       and candidate.expires > monotonic()):
                    chunk = next(chunks, None)
                    if chunk is None:
                        break
                    stream.write(chunk)
                    yield
                else:
                    return None, 0, 0
                if self._source(candidate.image.filename) != candidate.image.source:
                    return None, 0, 0
                stream.seek(0)
                return _prepare_stream(self.renpy, candidate.image.filename, stream, self.surface_limit,
                                       2 * self.surface_limit, perf_counter(), header_limit=16 * 1024)
        except Exception:
            return None, 0, 0

    def take(self, filename):
        active = self.active
        if (not plugin_cache_allowed() or active is None or active.dirty
                or not active.loading or active.image.filename != filename
                or current_thread() is not main_thread()):
            return None
        try:
            self._sync()
            candidate = self.candidate
            if active.dirty or candidate is None or candidate.token != active.token:
                return None
            if candidate.layer != active.layer or candidate.image != active.image:
                return None
            self._collect()
            if self.candidate is not candidate or candidate.ready is None:
                self.stats["misses"] += 1
                return None
            if self._source(filename) != candidate.image.source:
                self.stats["discarded"] += 1
                return None
            self.stats["hits"] += 1
            if candidate.native:
                self.stats["native_hits"] += 1
            return candidate.ready
        except Exception:
            self.stats["discarded"] += 1
        finally:
            candidate = self.candidate
            if candidate is not None and candidate.token == active.token:
                self._drop()
        return None
