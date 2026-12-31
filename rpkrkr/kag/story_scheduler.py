"""Bounded forward planning over read-only KAG label metadata."""

from collections import deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from heapq import heappop, heappush
from itertools import islice
from types import MappingProxyType


LabelKey = tuple[str, int, str]
Successors = Callable[[LabelKey], Iterable[LabelKey]]

WINDOW_LIMIT = 30
_SCAN_LIMIT = 4 * WINDOW_LIMIT
_EDGE_READ_LIMIT = 2 * WINDOW_LIMIT


@dataclass(frozen=True, slots=True)
class WindowUpdate:
    """Ordered window and cache changes, with one count per retained label."""

    keep: tuple[LabelKey, ...]
    added: tuple[LabelKey, ...]
    removed: tuple[LabelKey, ...]
    references: Mapping[LabelKey, int]


def _ordered_keys(keys, first=()):
    """Deduplicate in source order while bounding reads even with duplicates."""
    unique = dict.fromkeys(first)
    for key in islice(keys, _EDGE_READ_LIMIT):
        unique[key] = None
        if len(unique) == WINDOW_LIMIT:
            break
    return tuple(unique)


def _forward_paths(graph, current):
    """Cut each cyclic component at its entry and rank the surviving paths."""
    parents = {key: [] for key in graph}
    for source, targets in graph.items():
        for target in targets:
            parents[target].append(source)

    visited = {current}
    finished = []
    path = [(current, iter(graph[current]))]
    while path:
        source, targets = path[-1]
        target = next(targets, None)
        if target is None:
            finished.append(source)
            path.pop()
        elif target not in visited:
            visited.add(target)
            path.append((target, iter(graph[target])))

    # Reverse DFS assigns strongly connected components, including cycles
    # inside side branches or across multiple branch entries.
    assigned = set()
    cyclic = set()
    for source in reversed(finished):
        if source in assigned:
            continue
        component = [source]
        assigned.add(source)
        pending = [source]
        while pending:
            for parent in parents[pending.pop()]:
                if parent not in assigned:
                    assigned.add(parent)
                    component.append(parent)
                    pending.append(parent)
        if len(component) > 1 or source in graph[source]:
            cyclic.update(component)

    forward = {}
    depth = {}
    for source in finished:
        targets = graph[source]
        if source in cyclic:
            # The executing label can look ahead one step into its own loop
            # and still reach any of its direct exits.
            targets = tuple(t for t in targets if t != source) if source == current else ()
        forward[source] = targets
        # Every surviving edge ends at an earlier vertex in finish order.
        depth[source] = max((depth[target] + 1 for target in targets), default=0)
    return forward, depth, finished


class StoryScheduler:
    """Plan a window from externally supplied static or observed label edges."""

    def __init__(self):
        self.reset()

    def reset(self):
        """Clear the window and its branch overrides at a generation boundary."""
        self._distances = {}
        self._overrides = {}

    def set_candidates(self, source: LabelKey, targets: Iterable[LabelKey]):
        """Replace one label's outgoing edges with its current candidates."""
        candidates = _ordered_keys(targets)
        self._overrides.pop(source, None)
        self._overrides[source] = candidates
        if len(self._overrides) > WINDOW_LIMIT:
            del self._overrides[next(iter(self._overrides))]

    def select(self, source: LabelKey, target: LabelKey):
        """Use the actually chosen edge on the next refresh."""
        self.set_candidates(source, (target,))

    def clear_selection(self, source: LabelKey):
        """Restore the host-provided outgoing edges for this label."""
        self._overrides.pop(source, None)

    def _scan(self, current, successors):
        graph = {current: ()}
        linear = True
        pending = deque((current,))
        while pending:
            source = pending.popleft()
            if source in self._overrides:
                candidates = self._overrides[source]
            else:
                candidates = _ordered_keys(successors(source))
            targets = []
            for target in candidates:
                if target in graph:
                    linear = False
                else:
                    if len(graph) == _SCAN_LIMIT:
                        continue
                    graph[target] = ()
                    pending.append(target)
                targets.append(target)
            if len(targets) > 1:
                linear = False
            graph[source] = tuple(targets)
        return graph, linear

    def refresh(
        self,
        current: LabelKey | None,
        successors: Successors,
        *,
        active: Iterable[LabelKey] = (),
        linear_path=None,
    ) -> WindowUpdate:
        """Return the forward prediction window including current and active labels.

        The host supplies versioned label metadata and owns the actual execution
        stack and cache. Only added labels need warming. The window never holds
        more than 30 labels, so excessive roots or direct options are admitted
        in their supplied order. Active labels outside the current path only
        hold their own entries. If supplied, linear_path proves a static chain
        through the full scan limit, including the last vertex's outgoing
        edges. None delegates planning to the general graph scan.
        """
        roots = _ordered_keys(active, () if current is None else (current,))
        references = dict.fromkeys(roots, 1)
        distances = dict.fromkeys(roots, 0)
        if current is not None and len(roots) < WINDOW_LIMIT:
            path = None if linear_path is None else linear_path(
                current, _SCAN_LIMIT, self._overrides.keys())
            if path is None:
                graph, linear = self._scan(current, successors)
                if linear:
                    path = islice(graph, 1, None)
                else:
                    self._plan_graph(graph, current, references, distances)
            if path is not None:
                for distance, target in enumerate(path, start=1):
                    references[target] = references.get(target, 0) + 1
                    distances[target] = distance
                    if len(references) == WINDOW_LIMIT:
                        break

        keep = tuple(references)
        added = tuple(key for key in keep if key not in self._distances)
        removed = tuple(sorted(
            (key for key in self._distances if key not in references),
            key=self._distances.__getitem__,
            reverse=True,
        ))
        self._distances = distances
        self._overrides = {
            key: targets for key, targets in self._overrides.items() if key in references
        }
        return WindowUpdate(keep, added, removed, MappingProxyType(references))

    @staticmethod
    def _plan_graph(graph, current, references, distances):
        forward, depth, finished = _forward_paths(graph, current)

        # Admit the direct options of each expanded label before descending
        # into its longest remaining path. Shared descendants get one slot.
        scheduled = {current}
        pending = [(-depth[current], 0, current)]
        while pending and len(references) < WINDOW_LIMIT:
            _, _, source = heappop(pending)
            for target in forward[source]:
                references.setdefault(target, 0)
                if target not in scheduled and forward[target]:
                    heappush(pending, (-depth[target], len(scheduled), target))
                    scheduled.add(target)
                if len(references) == WINDOW_LIMIT:
                    break

        # Propagate prediction references through the retained graph. An
        # admitted join keeps each live parent reference, even after a
        # sibling branch is released. Longest distances put tails first.
        reachable = {current}
        for source in reversed(finished):
            if source not in reachable:
                continue
            for target in forward[source]:
                if target in references:
                    reachable.add(target)
                    references[target] += 1
                    distances[target] = max(
                        distances.get(target, 0), distances[source] + 1
                    )

