"""Session-only reuse and optional preparation of declared plugin computations."""

import struct
from collections import Counter, OrderedDict
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from sys import getsizeof
from threading import Event, current_thread, main_thread
from time import perf_counter
from types import GeneratorType


_MIB = 1024 * 1024
_ENTRY_OVERHEAD = 512
_MAX_VALUES = 4096
_MAX_DEPTH = 8
_WEB_SLICE_STEPS = 64
_WEB_SLICE_SECONDS = 0.0004
_MISSING = object()
_SUSPENDED = ContextVar("krkr_plugin_cache_suspended", default=False)
_IMMUTABLE_TYPES = (type(None), bool, int, float, bytes, str, tuple)


def plugin_cache_allowed():
    return not _SUSPENDED.get()


@contextmanager
def plugin_cache_activity(enabled, *, independent=False):
    if enabled and not independent:
        yield
        return
    token = _SUSPENDED.set(not enabled)
    try:
        yield
    finally:
        _SUSPENDED.reset(token)


def preserve_plugin_cache_activity(callback):
    """Preserve an enclosing opt-out when a plugin queues a host callback."""
    if plugin_cache_allowed():
        return callback

    def dispatch(*args, **kwargs):
        with plugin_cache_activity(False):
            return callback(*args, **kwargs)

    return dispatch


class _Uncacheable(ValueError):
    pass


def _inspect(value, limit, *, key=False):
    """Accept exact immutable builtins without calling user equality/hash/conversion."""
    remaining = limit
    count = 0

    def visit(item, depth):
        nonlocal remaining, count
        kind = type(item)
        if not any(kind is allowed for allowed in _IMMUTABLE_TYPES):
            raise _Uncacheable
        count += 1
        remaining -= getsizeof(item) + (64 if key else 0)
        if remaining < 0 or count > _MAX_VALUES or depth > _MAX_DEPTH:
            raise _Uncacheable
        if kind is tuple:
            if len(item) > _MAX_VALUES - count:
                raise _Uncacheable
            items = tuple(visit(part, depth + 1) for part in item)
            return (kind, items) if key else None
        if key:
            return kind, struct.pack("!d", item) if kind is float else item
        return None

    result = visit(value, 0)
    return result, limit - remaining


class PluginCacheScope:
    """A capability for one successful link, including exact-path aliases."""

    def __init__(self, gui, *, enabled=True):
        self.gui = gui
        self.enabled = enabled
        self.active = False
        self._operations = {}

    def activity(self):
        return plugin_cache_activity(self.enabled)

    def activate(self):
        self.active = True

    def close(self):
        self.active = False
        cache = getattr(self.gui, "runtime_plugin_cache", None)
        if cache is not None:
            cache.discard_scope(self)

    def pure(self, name, compute, *, steps=None):
        if (type(name) is not str or not name or name in self._operations
                or not callable(compute) or (steps is not None and not callable(steps))):
            raise ValueError("A unique computation name and callable implementations are required")
        operation = _PureOperation(self, compute, steps)
        self._operations[name] = operation
        return operation


class _PureOperation:
    def __init__(self, scope, compute, steps):
        self.scope = scope
        self.compute = compute
        self.steps = steps

    def _cache(self):
        if (self.scope.active and self.scope.enabled and plugin_cache_allowed()
                and current_thread() is main_thread()):
            return getattr(self.scope.gui, "runtime_plugin_cache", None)
        return None

    def __call__(self, *args):
        cache = self._cache()
        if cache is None:
            return self.compute(*args)
        return cache.call(self, args)

    def accepts_size(self, input_bytes, output_bytes):
        """Check the budget before copying a mutable host buffer for this computation."""
        cache = self._cache()
        return cache is not None and cache.accepts_sizes(input_bytes, output_bytes)

    def prepare(self, *args):
        """Offer a concrete set of immutable inputs to the idle scheduler."""
        cache = self._cache()
        return cache is not None and cache.offer(self, args)


@dataclass
class _Job:
    key: tuple
    args: tuple
    key_size: int
    reserve: int
    cancelled: Event
    future: object = None
    generator: GeneratorType | None = None


def _run_native(compute, args, cancelled):
    if cancelled.is_set():
        return _MISSING
    try:
        return compute(*args)
    except Exception:
        return _MISSING


class RuntimePluginCache:
    """One session's bounded plugin cache, using the existing runtime scheduler."""

    def __init__(self, estimate, *, mobile=False, web=False, submit=None, schedule=None, epoch=None):
        mobile = mobile or web
        self.byte_limit = (2 if mobile else 8) * _MIB
        self.item_limit = _MIB // 4 if mobile else _MIB
        self.total_limit = (64 if mobile else 192) * _MIB
        self.estimate = estimate
        self.web = web
        self.submit = submit
        self.schedule = schedule
        self.epoch = epoch
        self.current_epoch = _MISSING
        self.entries = OrderedDict()
        self.pending = OrderedDict()
        self.inflight = None
        self._retained = 0
        self.closed = False
        self.stats = Counter()

    @property
    def retained_bytes(self):
        pending = sum(job.reserve for job in self.pending.values())
        running = self.inflight.reserve if self.inflight is not None else 0
        return self._retained + pending + running

    @property
    def busy(self):
        job = self.inflight
        return job is not None and (not job.future.done() or self._web_task_interrupted(job))

    def snapshot(self):
        return {**self.stats, "hits": self.stats["hits"], "misses": self.stats["misses"],
                "retained_bytes": self.retained_bytes, "byte_limit": self.byte_limit,
                "entries": len(self.entries), "pending": len(self.pending), "inflight": self.busy}

    def _evict(self, key):
        _, size = self.entries.pop(key)
        self._retained -= size

    def _admit(self, size, *, evict=False):
        if self.closed or not 0 <= size <= self.byte_limit:
            return False
        try:
            used = self.estimate()
            if not 0 <= used:
                return False
        except Exception:
            return False
        deficit = max(self.retained_bytes + size - self.byte_limit, used + size - self.total_limit, 0)
        if deficit > self._retained or (deficit and not evict):
            return False
        while deficit > 0:
            key = next(iter(self.entries))
            deficit -= self.entries[key][1]
            self._evict(key)
            self.stats["evicted"] += 1
        return True

    def accepts_sizes(self, input_bytes, output_bytes):
        if (type(input_bytes) is not int or type(output_bytes) is not int
                or input_bytes < 0 or output_bytes < 0):
            return False
        size = input_bytes + output_bytes + _ENTRY_OVERHEAD
        if size > self.item_limit or self.retained_bytes - self._retained + size > self.byte_limit or self.closed:
            return False
        try:
            used = self.estimate()
            return 0 <= used <= self.total_limit - size + self._retained
        except Exception:
            return False

    def _key(self, operation, args):
        try:
            key, size = _inspect(args, self.item_limit - _ENTRY_OVERHEAD, key=True)
        except (_Uncacheable, MemoryError):
            return None, 0
        return (operation, key), size + _ENTRY_OVERHEAD

    def _store(self, key, value, key_size):
        if key in self.entries or value is _MISSING:
            return False
        try:
            _, size = _inspect(value, self.item_limit - key_size)
        except (_Uncacheable, MemoryError):
            return False
        size += key_size
        if not self._admit(size, evict=True):
            self.stats["budget_drops"] += 1
            return False
        try:
            self.entries[key] = value, size
        except MemoryError:
            return False
        self._retained += size
        return True

    def _cancel(self, job):
        job.cancelled.set()
        try:
            job.future.cancel()
        except Exception:
            pass
        self._close_web_generator(job)

    def _web_task_interrupted(self, job):
        return (self.web and job.future.cancelled() and not job.cancelled.is_set()
                and job.key[0].scope.active)

    @staticmethod
    def _close_web_generator(job):
        if job.generator is None or job.generator.gi_running:
            return
        generator, job.generator = job.generator, None
        try:
            generator.close()
        except Exception:
            pass

    def _collect(self):
        job = self.inflight
        if job is None or not job.future.done() or self._web_task_interrupted(job):
            return
        self.inflight = None
        self._close_web_generator(job)
        if job.cancelled.is_set() or job.future.cancelled() or not job.key[0].scope.active:
            self.stats["cancelled"] += 1
            return
        try:
            value = job.future.result()
        except Exception:
            value = _MISSING
        if self._store(job.key, value, job.key_size):
            self.stats["prepared"] += 1
        else:
            self.stats["discarded"] += 1

    def _sync(self):
        if self.closed:
            return False
        if self.epoch is not None:
            try:
                epoch = self.epoch()
            except Exception:
                self.reset()
                return False
            if self.current_epoch is _MISSING or epoch[0] != self.current_epoch[0]:
                self.reset()
            elif epoch != self.current_epoch:
                self._cancel_work()
            self.current_epoch = epoch
        self._collect()
        return True

    def call(self, operation, args):
        if not self._sync():
            return operation.compute(*args)
        key, size = self._key(operation, args)
        if key is None:
            return operation.compute(*args)
        cached = self.entries.get(key)
        if cached is not None:
            self.entries.move_to_end(key)
            self.stats["hits"] += 1
            return cached[0]
        self.stats["misses"] += 1
        self.pending.pop(key, None)
        if self.inflight is not None and self.inflight.key == key:
            self._cancel(self.inflight)
        epoch = self.current_epoch
        value = operation.compute(*args)
        if operation.scope.active and self._sync() and self.current_epoch == epoch:
            self._store(key, value, size)
        return value

    def offer(self, operation, args):
        if (self.web and (operation.steps is None or self.schedule is None)
                or not self.web and self.submit is None or not self._sync()):
            return False
        key, size = self._key(operation, args)
        if (key is None or len(self.pending) >= 16 or key in self.pending or key in self.entries
                or (self.inflight is not None and self.inflight.key == key)):
            return False
        reserve = size + self.item_limit
        if not self._admit(reserve, evict=True):
            self.stats["budget_drops"] += 1
            return False
        try:
            self.pending[key] = _Job(key, args, size, reserve, Event())
        except MemoryError:
            return False
        return True

    def advance(self, can_prepare):
        if not self._sync():
            return
        if self.web and self.inflight is not None:
            job = self.inflight
            if not can_prepare:
                self._cancel(job)
                self._collect()
            elif self._web_task_interrupted(job):
                self._resume_web(job)
            return
        if not can_prepare or self.inflight is not None or not self.pending:
            return
        _, job = self.pending.popitem(last=False)
        if not self._admit(job.reserve, evict=True):
            self.stats["budget_drops"] += 1
            return
        operation = job.key[0]
        try:
            if self.web:
                job.generator = self._run_web(operation, job)
                job.future = self._schedule_web(job)
            else:
                job.future = self.submit(_run_native, operation.compute, job.args, job.cancelled)
        except Exception:
            self._close_web_generator(job)
            self.stats["discarded"] += 1
            return
        self.inflight = job
        self.stats["submitted"] += 1

    def _resume_web(self, job):
        # The current estimate already includes this job's reservation.
        if self._admit(0, evict=True):
            try:
                job.future = self._schedule_web(job)
            except Exception:
                pass
            else:
                self.stats["resumed"] += 1
                return
        else:
            self.stats["budget_drops"] += 1
        self._cancel(job)
        self._collect()

    def _schedule_web(self, job):
        def run():
            # Ren'Py closes its task wrappers at the start of each interaction.
            # Keep the bounded work and its reservation in the cache job.
            try:
                while not job.cancelled.is_set():
                    next(job.generator)
                    yield
            except StopIteration as result:
                return result.value
            finally:
                if job.cancelled.is_set():
                    self._close_web_generator(job)
            return _MISSING

        task = run()
        try:
            return self.schedule(task)
        except Exception:
            task.close()
            raise

    def _run_web(self, operation, job):
        epoch = self.current_epoch
        try:
            if job.cancelled.is_set() or (self.epoch is not None and self.epoch() != epoch):
                return _MISSING
            steps = operation.steps(*job.args)
            if not isinstance(steps, GeneratorType):
                return _MISSING
            with closing(steps):
                while not job.cancelled.is_set():
                    if self.epoch is not None and self.epoch() != epoch:
                        return _MISSING
                    deadline = perf_counter() + _WEB_SLICE_SECONDS
                    try:
                        for _ in range(_WEB_SLICE_STEPS):
                            next(steps)
                            if job.cancelled.is_set() or perf_counter() >= deadline:
                                break
                    except StopIteration as result:
                        return result.value
                    yield
        except Exception:
            pass
        return _MISSING

    def discard_scope(self, scope):
        for key in tuple(self.entries):
            if key[0].scope is scope:
                self._evict(key)
        for key in tuple(self.pending):
            if key[0].scope is scope:
                del self.pending[key]
        if self.inflight is not None and self.inflight.key[0].scope is scope:
            self._cancel(self.inflight)
            if not self.web:
                # Complete the pure routine before releasing its link scope.
                try:
                    self.inflight.future.result()
                except Exception:
                    pass
        self._collect()

    def _cancel_work(self):
        self.pending.clear()
        if self.inflight is not None:
            self._cancel(self.inflight)

    def reset(self):
        self.entries.clear()
        self._retained = 0
        self._cancel_work()
        self._collect()

    def close(self):
        self.closed = True
        self.reset()
        if self.inflight is not None and not self.web:
            # A native pure function may finish after cancellation. Keep the
            # reservation until it exits before shutting down the shared worker.
            try:
                self.inflight.future.result()
            except Exception:
                pass
            self._collect()
