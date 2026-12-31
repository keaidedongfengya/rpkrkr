"""Discardable runtime image preparation. No KAG or TJS callbacks run here."""

import io
import os
import re
import sys
import threading
import time
from collections import Counter, OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor

from .kag.scenario import scenario_generation
from .plugin_cache import plugin_cache_allowed
from .runtime_learning import RuntimeLearning
from .tjs.image_header import read_image_header, read_image_header_limited
from .tjs.image_source import ImageSource, _stat_stamp, _stock_loader, image_source


_MIB = 1024 * 1024
_RASTER = {".png", ".bmp", ".jpg", ".jpeg"}
_WAIT = re.compile(r"(?:\[(?:l|p|s)\](?:\s*\[(?:cm|ct)\])*\s*\\?|^@(?:l|p|s))\s*$", re.I)
_LAYOUT = re.compile(r"(?:\[(?:cm|ct)\]|@(?:cm|ct))", re.I)
_TAG = re.compile(r"(?:@(?P<at>image|trans)\s+(?P<a>[^\[\]]+)|\[(?P<in>image|trans)\s+(?P<b>[^\[\]]+)\])", re.I)
_ARG = re.compile(r'''\s*([a-zA-Z_][\w-]*)\s*=\s*(?:"([^"\\]*)"|'([^'\\]*)'|([^\s"'\\]+))''')


def literal_images(parser):
    """Look ahead inside the current source at an actual input wait."""
    start = parser.tag_line
    lines = parser.lines
    if (parser.line_buffer_using or parser.if_level or parser.recording_macro
            or not 0 <= start < len(lines) or not _WAIT.search(lines[start][-192:])):
        return ()
    found = []
    for index in range(start + 1, min(len(lines), start + 33)):
        raw = lines[index]
        if len(raw) > 1024:
            break
        line = raw.strip()
        if not line or line.startswith(";") or _LAYOUT.fullmatch(line):
            continue
        match = _TAG.fullmatch(line)
        if match is None:
            if line.startswith(("*", "@")) or "[" in line:
                break
            continue
        fields = match["a"] or match["b"]
        values = {}
        position = 0
        while fields[position:].strip():
            arg = _ARG.match(fields, position)
            if arg is None:
                return tuple(found)
            key = arg[1].lower()
            value = next(value for value in arg.groups()[1:] if value is not None)
            if key in values or key == "cond" or value.startswith(("&", "%")):
                return tuple(found)
            values[key] = value
            position = arg.end()
        name = values.get("storage" if (match["at"] or match["in"]).lower() == "image" else "rule")
        if (name and len(name) <= 192 and not name.startswith("/")
                and not any(char in name for char in ":>?*\\@")
                and all(part not in ("", ".", "..") for part in name.split("/"))
                and name not in found):
            found.append(name)
        if len(found) >= 8 or (match["at"] or match["in"]).lower() == "trans":
            break
    return tuple(found)


def _prepare(renpy, filename, source, pixel_limit, *, max_padded_bytes=None):
    start = time.perf_counter()
    return _prepare_stream(renpy, filename, io.BytesIO(source.read()), pixel_limit, max_padded_bytes, start)


def _prepare_stream(renpy, filename, stream, pixel_limit, max_padded_bytes, start, *, header_limit=None):
    extension = os.path.splitext(filename.lower())[1]
    if header_limit is None:
        fields = read_image_header(stream, extension)
    else:
        fields = read_image_header_limited(stream, extension, header_limit)
    width, height = abs(fields["width"]), abs(fields["height"])
    if not (width and height and width * height * 4 <= pixel_limit):
        return None, 0, time.perf_counter() - start
    if max_padded_bytes is not None and (width + 4) * (height + 4) * 4 > max_padded_bytes:
        return None, 0, time.perf_counter() - start
    stream.seek(0)
    surface = renpy.display.pgrender.load_image(stream, filename)
    if surface.get_size() != (width, height):
        return None, 0, time.perf_counter() - start
    return surface, width * height * 4, time.perf_counter() - start


def estimated_bytes(renpy, backend, parser, *, include_prepared_images=False):
    """Admission estimate. Live renderer resources are owned by their callers."""
    from .kag.parser import scenario_cache_bytes

    cache = renpy.display.im.cache
    total = 4 * cache.get_total_size()
    total += backend._bitmap_cache_bytes + backend._decoded_image_bytes
    pixel_cache = backend.runtime_pixel_cache
    if pixel_cache is not None:
        total += pixel_cache.retained_bytes
    learning = getattr(backend, "runtime_learning", None)
    if learning is not None:
        total += learning.retained_bytes
    prefetch = getattr(backend, "runtime_prefetch", None)
    if prefetch is not None:
        total += prefetch.pixel_bytes
        if include_prepared_images:
            total += prefetch.ready_bytes
            if prefetch.inflight is not None and prefetch.inflight[1] is not None:
                total += 2 * prefetch.file_limit + 3 * prefetch.surface_limit
    dynamic = getattr(backend, "runtime_dynamic_images", None)
    if dynamic is not None:
        total += dynamic.retained_bytes
    prediction = getattr(backend, "callback_image_prediction", None)
    if prediction is not None:
        total += prediction.retained_bytes
    plugin_cache = getattr(backend, "runtime_plugin_cache", None)
    if plugin_cache is not None:
        total += plugin_cache.retained_bytes
    total += scenario_cache_bytes(parser)
    root = getattr(backend, "root", None)
    seen = set()

    def charge(buffer):
        if buffer is None or id(buffer) in seen:
            return 0
        seen.add(id(buffer))
        return sys.getsizeof(buffer)

    for entry in backend.loaded.values():
        layer = entry.get("layer")
        buffers = [entry.get("pixels")]
        if layer is not None:
            buffers.extend(layer.get(field) for field in ("_pixels", "_deferred_pixels", "_province_only"))
        for bitmap in buffers:
            if bitmap is not None:
                total += charge(bitmap.data) + charge(bitmap.province)
    if root is not None:
        total += 256 * len(root._cache)
        for snapshot in (root._trans_old, root._trans_new, root._trans_static):
            if snapshot is None:
                continue
            # The SDK may keep both the composed frame and its texture.
            total += 8 * renpy.config.screen_width * renpy.config.screen_height
            for entry in snapshot.entries:
                image = entry.get("bitmap_image")
                if image is not None:
                    total += charge(image.rgba)
    return total


def _prepare_pixels(key):
    from .tjs.layer_pixels import LayerPixels

    operation, options, source = key
    before = time.perf_counter()
    if operation is LayerPixels.box_blur:
        width, height, radius_x, radius_y, weighted = options
        pixels = LayerPixels(width, height, source)
        pixels.box_blur(radius_x, radius_y, alpha_weighted=weighted)
        result = pixels.data
    else:
        result = operation(source, *options)
    return bytes(result), time.perf_counter() - before


class RuntimePrefetch:
    """One in-flight decode. Completed surfaces are published on actual use."""

    def __init__(self, renpy, backend, active_parser, *, mobile=False, learning=None, enabled=True):
        self.renpy = renpy
        self.backend = backend
        self.active_parser = active_parser
        self.learning = learning
        self.enabled = enabled
        self.total_limit = (64 if mobile else 192) * _MIB
        self.ready_limit = (2 if mobile else 8) * _MIB
        self.file_limit = (1 if mobile else 2) * _MIB
        self.surface_limit = (1 if mobile else 4) * _MIB
        self.epoch = None
        self.route = None
        self.anchor = None
        self.generation = 0
        self.pending = deque()
        self.ready = OrderedDict()
        self.ready_bytes = 0
        self.pixel_candidate = None
        self.pixel_ready = None
        self.pixel_attempt = None
        self.pixel_generation = 0
        self.inflight = None
        self.executor = None
        self.stats = Counter()

    def reset(self, *, keep_ready=False, keep_pixel_history=False):
        self.generation += 1
        self.route = None
        self.anchor = None
        self.pending.clear()
        self.clear_pixels(keep_history=keep_pixel_history)
        if not keep_ready:
            self.stats["unused"] += len(self.ready)
            self.ready.clear()
            self.ready_bytes = 0
        if self.inflight is not None:
            future = self.inflight[-1]
            if future.cancel() or future.done():
                if self.inflight[1] is None:
                    self.stats["pixel_cancelled"] += 1
                self.inflight = None
            # A running decode still owns its reservation. _collect discards
            # its result based on the old generation before pump can run again.

    @staticmethod
    def _epoch(parser):
        return id(parser), parser.runtime_generation, scenario_generation()

    @staticmethod
    def _route(parser):
        if not parser.storage_name or not parser.lines:
            return None
        return (parser.storage_name, parser.lines.index["version"], parser.label,
                parser.runtime_transfer_serial)

    def update(self, parser, waiting, *, can_prepare=True):
        epoch = self._epoch(parser) if parser is not None else None
        if epoch != self.epoch:
            self.reset()
            if self.learning is not None:
                self.learning.reset()
                self.learning.attach(parser)
            self.epoch = epoch
        if parser is None:
            self._collect()
            return
        route = self._route(parser)
        if self.route is not None and route != self.route:
            self.reset(keep_pixel_history=route is not None and self.route[:3] == route[:3])
        self._collect(parser)
        if route is None:
            return
        if not waiting:
            self.pending.clear()
            return
        anchor = parser.runtime_wait_serial, parser.runtime_wait_position
        if anchor[1] is None or parser.tag_line != anchor[1][0]:
            return
        learned = self.learning.observe_wait(parser, epoch) if self.learning is not None else ()
        if not can_prepare:
            return
        if self.anchor != anchor:
            # A following wait may be processed before the preceding image is
            # rendered. Completed surfaces remain available along this route.
            self.reset(keep_ready=self.route == route, keep_pixel_history=True)
            self.route = route
            self.anchor = anchor
            story = parser._story
            if story is None or (story.current is not None and story.current[:2] == route[:2]):
                self.pending.extend(dict.fromkeys((*learned, *literal_images(parser))))
            if learned:
                self.stats["learned_candidates"] += len(learned)
        self.pump(parser)
        self._submit_pixel(parser)

    def _collect(self, parser=None):
        if self.inflight is None or not self.inflight[-1].done():
            return
        generation, filename, source, future = self.inflight
        self.inflight = None
        if generation != self.generation or future.cancelled():
            self.stats["pixel_cancelled" if filename is None else "cancelled"] += 1
            return
        if filename is None:
            self._collect_pixel(parser, source, future)
            return
        try:
            surface, size, elapsed = future.result()
            if surface is None or image_source(self.renpy, filename) != source:
                self.stats["discarded"] += 1
                return
        except Exception:
            self.stats["discarded"] += 1
            return
        if (size > self.ready_limit
                or estimated_bytes(self.renpy, self.backend, parser) + self.ready_bytes + size > self.total_limit):
            self.stats["budget_drops"] += 1
            return
        while self.ready and self.ready_bytes + size > self.ready_limit:
            _, (_, _, count) = self.ready.popitem(last=False)
            self.ready_bytes -= count
            self.stats["unused"] += 1
        self.ready[filename] = source, surface, size
        self.ready_bytes += size
        self.stats["prepared"] += 1
        self.stats["prepare_us"] += round(elapsed * 1_000_000)
        self.stats["peak_ready_bytes"] = max(self.stats["peak_ready_bytes"], self.ready_bytes)

    @property
    def busy(self):
        return self.inflight is not None and not self.inflight[-1].done()

    def _worker_unavailable(self):
        dynamic = getattr(self.backend, "runtime_dynamic_images", None)
        prediction = getattr(self.backend, "callback_image_prediction", None)
        plugin_cache = getattr(self.backend, "runtime_plugin_cache", None)
        return (self.inflight is not None or (dynamic is not None and dynamic.busy)
                or (prediction is not None and prediction.busy)
                or (plugin_cache is not None and plugin_cache.busy))

    def pump(self, parser):
        if self._worker_unavailable() or not self.pending:
            return
        # Reserve encoded buffers plus the decoder and its output surface.
        reserve = 2 * self.file_limit + 3 * self.surface_limit
        # Glyph drawing can fill its cache between prefetch ticks.
        pixel_cache = self.backend.runtime_pixel_cache
        if pixel_cache is not None:
            reserve += max(0, pixel_cache.byte_limit - pixel_cache.retained_bytes)
        used = estimated_bytes(self.renpy, self.backend, parser) + 256 * len(self.pending)
        if used + self.ready_bytes + reserve > self.total_limit:
            self.stats["budget_drops"] += len(self.pending)
            self.pending.clear()
            return
        self.stats["peak_estimate_bytes"] = max(self.stats["peak_estimate_bytes"], used + self.ready_bytes + reserve)
        name = self.pending.popleft()
        try:
            if not _stock_loader(self.renpy):
                return
            storage = self.backend.storage
            if any(storage.plugin_storage_scheme(path) for path in (*storage.auto_paths, *storage.search_paths)):
                return
            filename = self.backend.resolve_image(name)
            if not filename or filename in self.ready or os.path.splitext(filename.lower())[1] not in _RASTER:
                return
            image = self.renpy.display.im.Image(filename).get_oversampled_image()
            filename = image.filename
            if filename in self.ready or os.path.splitext(filename.lower())[1] not in _RASTER:
                return
            if image in self.renpy.display.im.cache.cache:
                self.stats["already_cached"] += 1
                return
            source = image_source(self.renpy, filename)
            if source is None or not 0 < source.size <= self.file_limit:
                return
            future = self._submit(_prepare, self.renpy, filename, source, self.surface_limit)
            self.inflight = self.generation, filename, source, future
            self.stats["submitted"] += 1
        except Exception:
            self.stats["discarded"] += 1

    def _submit(self, operation, *arguments, **options):
        if self.executor is None:
            self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="krkr-prefetch")
        return self.executor.submit(operation, *arguments, **options)

    def close(self):
        self.reset()
        if self.executor is not None:
            self.executor.shutdown(wait=False, cancel_futures=True)
            self.executor = None

    @property
    def pixel_bytes(self):
        candidate_key = self.pixel_candidate[2] if self.pixel_candidate is not None else None
        history = 256 + len(candidate_key[2]) if candidate_key is not None else 0
        ready = 256 + len(self.pixel_ready[1]) if self.pixel_ready is not None else 0
        if self.inflight is None or self.inflight[1] is not None:
            return history + ready
        _, key, size = self.inflight[2]
        detached_input = 256 + len(key[2]) if key is not candidate_key else 0
        return history + ready + detached_input + 256 + size

    def clear_pixels(self, *, keep_history=False):
        self.pixel_generation += 1
        self.pixel_attempt = None
        if self.pixel_ready is not None:
            self.stats["pixel_unused"] += 1
            self.pixel_ready = None
        if not keep_history:
            self.pixel_candidate = None

    def observe_pixels(self, key, size):
        if (not plugin_cache_allowed() or threading.current_thread() is not threading.main_thread()
                or self.learning is None
                or len(key[2]) + size + 512 > 64 * 1024
                or max(key[1][:2]) > 256):
            return
        from .tjs.layer_pixels import LayerPixels, _alpha_box_blur, _blur_bitmap_glyph

        operation, options, _ = key
        if operation not in (LayerPixels.box_blur, _alpha_box_blur, _blur_bitmap_glyph):
            return
        radii = options[2:4] if operation is LayerPixels.box_blur else options[2:3]
        if not all(0 <= radius <= 8 for radius in radii):
            return
        active = self.backend.runtime_parser()
        if active is None or self.route != self._route(active):
            return
        context = self.learning.pixel_context(self._epoch(active), running=True)
        if context is not None and (self.pixel_candidate is None or self.pixel_candidate[0] != context):
            self.clear_pixels()
            self.pixel_candidate = context, self.learning.completed_visits(context), key, size
            self.stats["pixel_peak_bytes"] = max(self.stats["pixel_peak_bytes"], self.pixel_bytes)

    def _submit_pixel(self, parser):
        if self._worker_unavailable() or self.pixel_candidate is None or self.pixel_attempt == self.anchor:
            return
        cache = self.backend.runtime_pixel_cache
        context, visits, key, size = self.pixel_candidate
        if (cache is None or self.learning.pixel_context(self.epoch, running=False) != context
                or self.learning.completed_visits(context) <= visits or cache.has_result(key)):
            return
        self.pixel_attempt = self.anchor
        reserve = 128 * 1024 + 12 * (len(key[2]) + size)
        reserve += max(0, cache.byte_limit - cache.retained_bytes)
        used = estimated_bytes(self.renpy, self.backend, parser) + self.ready_bytes
        if used + reserve > self.total_limit:
            self.stats["pixel_budget_drops"] += 1
            return
        self.stats["peak_estimate_bytes"] = max(self.stats["peak_estimate_bytes"], used + reserve)
        try:
            future = self._submit(_prepare_pixels, key)
        except Exception:
            self.stats["pixel_failures"] += 1
            return
        self.inflight = self.generation, None, (self.pixel_generation, key, size), future
        self.stats["pixel_submitted"] += 1
        self.stats["pixel_peak_bytes"] = max(self.stats["pixel_peak_bytes"], self.pixel_bytes)

    def _collect_pixel(self, parser, source, future):
        generation, key, size = source
        if generation != self.pixel_generation:
            self.stats["pixel_cancelled"] += 1
            return
        try:
            result, elapsed = future.result()
        except Exception:
            self.stats["pixel_failures"] += 1
            return
        if (len(result) != size or not self.pixel_candidate or key != self.pixel_candidate[2]
                or estimated_bytes(self.renpy, self.backend, parser) + self.ready_bytes + size + 256 > self.total_limit):
            self.stats["pixel_discarded"] += 1
            return
        self.pixel_ready = key, result
        self.stats["pixel_prepared"] += 1
        self.stats["pixel_prepare_us"] += round(elapsed * 1_000_000)
        self.stats["pixel_peak_bytes"] = max(self.stats["pixel_peak_bytes"], self.pixel_bytes)

    def take_pixel(self, key):
        if (not plugin_cache_allowed() or threading.current_thread() is not threading.main_thread()
                or self.pixel_candidate is None or self.pixel_candidate[2] != key):
            return None
        parser = self.backend.runtime_parser()
        if parser is None or self.epoch != self._epoch(parser) or self.route != self._route(parser):
            return None
        if self.learning.pixel_context(self.epoch, running=True) != self.pixel_candidate[0]:
            return None
        self._collect(parser)
        if self.pixel_ready is None or self.pixel_ready[0] != key:
            return None
        _, result = self.pixel_ready
        self.pixel_ready = None
        self.stats["pixel_hits"] += 1
        return result

    def take(self, filename):
        if not plugin_cache_allowed() or threading.current_thread() is not threading.main_thread():
            return None
        parser = self.active_parser()
        if parser is None or self.anchor is None:
            return None
        if self.epoch != self._epoch(parser) or self.route != self._route(parser):
            self.reset()
            return None
        self._collect(parser)
        record = self.ready.pop(filename, None)
        if record is None:
            self.stats["fallbacks"] += 1
            return None
        source, surface, size = record
        self.ready_bytes -= size
        try:
            if image_source(self.renpy, filename) != source:
                self.stats["discarded"] += 1
                return None
        except Exception:
            self.stats["discarded"] += 1
            return None
        self.stats["hits"] += 1
        return surface
