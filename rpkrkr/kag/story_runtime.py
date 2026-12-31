"""Connect the forward label window to observed KAG positions and source blocks."""

from collections import OrderedDict
from itertools import repeat
from weakref import WeakValueDictionary, finalize

from .scenario import CHOICE_TAGS, _WAIT_TAGS, cached_scenario, scenario_generation
from .story_scheduler import StoryScheduler


def _release(entries):
    for scene, nodes, _ in entries.values():
        scene.release_window(nodes)
    entries.clear()


class StoryRuntime:
    def __init__(self, temporary):
        self.scheduler = StoryScheduler()
        self.byte_limit = (2048 if temporary else 512) * 1024
        self.scenes = WeakValueDictionary()
        self.warm = {}
        self._release = finalize(self, _release, self.warm)
        self.reset()

    def reset(self, *, invalidated=False):
        if invalidated:
            self.warm.clear()
        else:
            _release(self.warm)
        self.scheduler.reset()
        self.scenes.clear()
        self.cache_generation = scenario_generation()
        self.observed = OrderedDict()
        self.choices = OrderedDict()
        self.frames = {}
        self.current = None
        self.label_range = (0, 0)
        self.window = None
        self.warm_bytes = 0
        self.dirty_choices = set()

    def _check_generation(self):
        if self.cache_generation != scenario_generation():
            self.reset(invalidated=True)

    def key(self, position):
        storage, scene, line = position
        if not storage or storage.lower().endswith(".asd") or not scene:
            return None
        version = scene.index["version"]
        self.scenes[storage, version] = scene
        return storage, version, scene.label_at(line)

    @staticmethod
    def _cached(parser, storage):
        return cached_scenario(parser.loader, storage, parser.scenario_blocks,
                               parser.scenario_temporary, parser.story_window)

    def _target(self, parser, source, storage, label):
        if not storage or storage == source[0]:
            storage = source[0]
            scene = self.scenes.get(source[:2])
        else:
            scene = self._cached(parser, storage)
        if not scene or storage.lower().endswith(".asd"):
            return None
        if label:
            name = label.lstrip("*")
            line = scene.label_lines.get(name)
            if line is None:
                lower = name.lower()
                line = next((value for key, value in scene.label_lines.items()
                             if key.lower() == lower), None)
            if line is None:
                return None
        else:
            line = 0
        return self.key((storage, scene, line))

    def _successors(self, parser, source):
        scene = self.scenes.get(source[:2])
        if not scene:
            return
        yield from self.observed.get(source, ())
        fallthrough = True
        for kind, storage, label, unconditional in scene.story_flows.get(source[2], ()):
            if kind != "return" and (storage or label):
                target = self._target(parser, source, storage, label)
                if target is not None:
                    yield target
            if unconditional and kind in ("jump", "return"):
                fallthrough = False
                break
        if fallthrough:
            following = scene.label_after(source[2])
            if following is not None:
                yield source[0], source[1], following

    def _linear_path(self, source, limit, overrides):
        storage, version, label = source
        scene = self.scenes.get((storage, version))
        if not scene:
            return None
        labels = scene.linear_labels(label, limit)
        if labels is None:
            return None
        if self.observed and not self.observed.keys().isdisjoint(
                zip(repeat(storage), repeat(version), labels)):
            return None
        if overrides and not overrides.isdisjoint(
                zip(repeat(storage), repeat(version), labels)):
            return None
        return zip(repeat(storage), repeat(version), labels[1:])

    def push(self, frame, position):
        self._check_generation()
        key = self.key(position)
        if key is not None:
            self.frames[id(frame)] = key

    def pop(self, frame):
        self.frames.pop(id(frame), None)

    def drop_frames(self, parser):
        self.frames.clear()
        self._refresh(parser, self.current)

    def _active(self, parser):
        for frame in reversed(parser.call_stack):
            key = self.frames.get(id(frame))
            if key is None or self.scenes.get(key[:2]) is None:
                storage = frame["storage"]
                scene = parser.lines if storage == parser.storage_name else self._cached(parser, storage)
                key = self.key((storage, scene, frame["line"]))
            if key is not None:
                yield key

    def _refresh(self, parser, current):
        self.current = current
        if current is not None:
            scene = self.scenes.get(current[:2])
            if scene is not None:
                following = scene.label_after(current[2])
                self.label_range = (scene.label_lines.get(current[2], 0),
                                    scene.label_lines.get(following, len(scene)))
        self.window = self.scheduler.refresh(
            current, lambda source: self._successors(parser, source),
            active=self._active(parser), linear_path=self._linear_path)
        for key in self.window.removed:
            previous = self.warm.pop(key, None)
            if previous is not None:
                scene, nodes, size = previous
                scene.release_window(nodes)
                scene.release_label(key[2])
                self.warm_bytes -= size
        for key in self.window.keep:
            if key not in self.warm:
                scene = self.scenes.get(key[:2])
                if scene is not None:
                    nodes, size = scene.warm_label(key[2], self.byte_limit - self.warm_bytes)
                    if nodes:
                        self.warm[key] = scene, nodes, size
                        self.warm_bytes += size

    def observe(self, parser, position, tag):
        self._check_generation()
        storage, scene, line = position
        current = self.current
        if (current is None or storage != current[0] or scene is not self.scenes.get(current[:2])
                or not self.label_range[0] <= line < self.label_range[1]):
            current = self.key(position)
        if current is None:
            return
        name = tag.get("tagname")
        if name in CHOICE_TAGS:
            storage = tag.get("storage") or ""
            label = tag.get("target") or tag.get("label") or ""
            if isinstance(storage, str) and isinstance(label, str) and (storage or label):
                if current not in self.choices:
                    self.choices[current] = {}
                    if len(self.choices) > 30:
                        oldest, _ = self.choices.popitem(last=False)
                        self.dirty_choices.discard(oldest)
                options = self.choices[current]
                if len(options) < 60 and (storage, label) not in options:
                    options[storage, label] = None
                    self.dirty_choices.add(current)
        if current in self.dirty_choices and name in _WAIT_TAGS:
            options = self.choices[current]
            targets = [key for storage, label in options
                       if (key := self._target(parser, current, storage, label)) is not None]
            if targets:
                self.scheduler.set_candidates(current, targets)
            else:
                self.scheduler.clear_selection(current)
            self.dirty_choices.remove(current)
            self._refresh(parser, current)
        elif current != self.current:
            self._refresh(parser, current)

    def transfer(self, parser, source, target, kind):
        self._check_generation()
        before = self.key(source) if source is not None else None
        after = self.key(target)
        if after is None:
            return kind
        refresh = after != self.current or kind in ("call", "return")
        if before is not None:
            if kind == "navigate":
                options = self.choices.pop(before, ())
                self.dirty_choices.discard(before)
                if options:
                    refresh = True
                    if any(self._target(parser, before, storage, label) == after
                           for storage, label in options):
                        kind = "selection"
                        self.scheduler.select(before, after)
                    else:
                        self.scheduler.clear_selection(before)
            if before != after:
                edges = self.observed.setdefault(before, {})
                edges[after] = None
                if len(edges) > 30:
                    del edges[next(iter(edges))]
                self.observed.move_to_end(before)
                if len(self.observed) > 120:
                    self.observed.popitem(last=False)
        if refresh:
            self._refresh(parser, after)
        return kind

    def snapshot(self):
        self._check_generation()
        window = self.window
        return {
            "forwardWindow": window.keep if window else (),
            "windowAdded": window.added if window else (),
            "windowRemoved": window.removed if window else (),
            "windowReferences": tuple({"key": key, "count": references}
                                      for key, references in window.references.items()) if window else (),
            "windowBodyBytes": self.warm_bytes,
            "windowWarmedLabels": tuple(self.warm),
        }
