"""Ordered resource candidates and scoped hints for the Ren'Py loader."""

from collections import OrderedDict
from itertools import islice
from sys import getsizeof
from threading import RLock
from types import FunctionType
from weakref import WeakSet


_plain_asset_callbacks = WeakSet()
_UNTRUSTED_CALLBACK = object()
_PLAN_BYTES = 4 * 1024 * 1024
_PLAN_COUNT = 512
_PLAN_CANDIDATES = 512


class _CandidatePlan:
    __slots__ = ("prefix", "exhausted", "size")

    def __init__(self, key):
        name, extensions = key
        self.prefix = []
        self.exhausted = False
        # Include the key, list, and a conservative allowance for the LRU entry.
        self.size = (192 + getsizeof(self) + getsizeof(self.prefix) + getsizeof(key)
                     + getsizeof(name) + getsizeof(extensions) + sum(map(getsizeof, extensions)))


class CandidatePlans:
    """Keep bounded prefixes of candidate sequences. Every probe still runs."""

    def __init__(self):
        self._context = None
        self._plans = OrderedDict()
        self._size = 0
        self._lock = RLock()

    def _trim(self):
        while self._size > _PLAN_BYTES or len(self._plans) > _PLAN_COUNT:
            _, plan = self._plans.popitem(last=False)
            self._size -= plan.size

    def candidates(self, context, name, extensions, generate):
        key = name, extensions
        with self._lock:
            if context != self._context:
                self._plans.clear()
                self._size = 0
                self._context = context
            plan = self._plans.get(key)
            if plan is None:
                plan = self._plans[key] = _CandidatePlan(key)
                self._size += plan.size
                self._trim()
            else:
                self._plans.move_to_end(key)
            prefix_length = len(plan.prefix)
            exhausted = plan.exhausted

        yield from islice(plan.prefix, prefix_length)
        if exhausted:
            return

        # A previous lookup may have stopped at a hit. Generate beyond that
        # prefix lazily if a later request needs to continue its search.
        for offset, pair in enumerate(islice(generate(name, extensions), prefix_length, None), prefix_length):
            if offset < _PLAN_CANDIDATES:
                with self._lock:
                    if self._plans.get(key) is plan and len(plan.prefix) == offset:
                        before = getsizeof(plan.prefix)
                        plan.prefix.append(pair)
                        size = getsizeof(plan.prefix) - before + getsizeof(pair) + sum(map(getsizeof, pair))
                        plan.size += size
                        self._size += size
                        self._trim()
            yield pair

        with self._lock:
            if len(plan.prefix) < _PLAN_CANDIDATES:
                plan.exhausted = True


def register_plain_asset_callback(callback, previous):
    """Track backend wrappers whose predecessors cannot handle plain asset names."""
    if previous is None or (type(previous) is FunctionType and previous in _plain_asset_callbacks):
        _plain_asset_callbacks.add(callback)


def _plain_callback(renpy, asset):
    if asset.lstrip("/").startswith("_rpkrkr_"):
        return _UNTRUSTED_CALLBACK
    config = getattr(renpy, "config", None)
    callback = getattr(config, "loadable_callback", None)
    if callback is None or (type(callback) is FunctionType and callback in _plain_asset_callbacks):
        return callback
    return _UNTRUSTED_CALLBACK


def can_index_loose_files(renpy, asset):
    loader = getattr(renpy, "loader", None)
    can_index = getattr(loader, "_can_index_loose_files", None)
    if can_index is None:
        return False
    callback = _plain_callback(renpy, asset)
    return callback is not _UNTRUSTED_CALLBACK and can_index(renpy.loadable, callback)


def asset_loadable(renpy, asset, possible_loose_file=None):
    if possible_loose_file is not None:
        loader = getattr(renpy, "loader", None)
        indexed_loadable = getattr(loader, "_loadable_with_loose_file_index", None)
        if indexed_loadable is not None:
            callback = _plain_callback(renpy, asset)
            return indexed_loadable(renpy.loadable, asset, possible_loose_file, callback)
    return renpy.loadable(asset)
