"""Resource observations associated with actual KAG waits and execution."""

from collections import Counter, OrderedDict
from dataclasses import dataclass, field
from weakref import ref

from .kag.scenario import scenario_generation


@dataclass(frozen=True, slots=True)
class WaitAnchor:
    # Runtime epochs distinguish parser replacement, restores, and cache resets.
    epoch: tuple
    storage: str
    version: int
    label: str
    node: int | None
    line: int
    column: int
    # The occurrence distinguishes successive waits at the same coordinates.
    occurrence: int

    @property
    def position(self):
        return self.storage, self.version, self.label, self.node, self.line, self.column


@dataclass(frozen=True, slots=True)
class Candidate:
    name: str
    support: int
    visits: int


@dataclass(slots=True)
class _History:
    visits: int = 0
    resources: Counter = field(default_factory=Counter)

    @property
    def observations(self):
        return self.visits + sum(self.resources.values())

    def age(self):
        self.visits //= 2
        self.resources = Counter({name: count // 2 for name, count in self.resources.items()
                                  if count > 1})


@dataclass(slots=True)
class _Visit:
    anchor: WaitAnchor
    context: tuple
    offered: tuple[Candidate, ...]
    running: bool = False
    branched: bool = False
    observed: set[str] = field(default_factory=set)
    eligible: set[str] = field(default_factory=set)


class RuntimeLearning:
    """Bounded confidence from completed intervals between actual waits."""

    def __init__(self, *, max_contexts=512, max_resources=16, max_observations=4096):
        self.max_contexts = max(1, int(max_contexts))
        self.max_resources = max(1, int(max_resources))
        self.max_observations = max(2, int(max_observations))
        self.generation = 0
        self.contexts = OrderedDict()
        self.stats = Counter()
        self.observations = 0
        self._epoch = None
        self._route = None
        self._visit = None
        self._parser = None

    @staticmethod
    def epoch(parser):
        return id(parser), parser.runtime_generation, scenario_generation()

    def attach(self, parser):
        previous = self._parser() if self._parser is not None else None
        if previous is not parser:
            if previous is not None:
                previous.runtime_learning = None
            self._parser = ref(parser) if parser is not None else None
        if parser is not None:
            parser.runtime_learning = self

    def observe_wait(self, parser, epoch):
        previous = self._visit
        if (previous is not None and previous.anchor.epoch == epoch
                and previous.anchor.occurrence == parser.runtime_wait_serial):
            return tuple(candidate.name for candidate in previous.offered)
        line, following_line, following_column = parser.runtime_wait_position
        node = parser.get_execution_node(line)
        position = WaitAnchor(
            epoch, parser.storage_name, parser.lines.index["version"],
            parser.label or "", node["id"] if node else None, line,
            following_column if following_line == line else -1, parser.runtime_wait_serial,
        )
        return tuple(candidate.name for candidate in self.wait(position))

    def begin_execution(self, parser):
        if self._visit is not None and not self._visit.running:
            self.resume(self.epoch(parser))

    def pixel_context(self, epoch, *, running):
        visit = self._visit
        if (visit is not None and visit.anchor.epoch == epoch
                and visit.running == running and not visit.branched):
            return self.generation, visit.context
        return None

    def completed_visits(self, context):
        generation, position = context
        history = self.contexts.get(position) if generation == self.generation else None
        return history.visits if history is not None else 0

    def record_condition(self, parser, column, result):
        self.branch(self.epoch(parser), (
            parser.storage_name, parser.lines.index["version"], parser.tag_line, column, result,
        ))

    def record_transfer(self, parser, source, target, *, selected):
        before_storage, before_scene, before_line = source
        after_storage, after_scene, after_line = target
        decision = (before_storage, before_scene.index["version"], before_line,
                    after_storage, after_scene.index["version"], after_line) if selected else None
        self.branch(self.epoch(parser), decision)

    def observe(self, parser, name):
        if parser is not None:
            self.observe_resource(self.epoch(parser), name)

    @property
    def retained_bytes(self):
        return 1024 * len(self.contexts) + 768 * self.observations + 32 * 768

    def reset(self):
        self.generation += 1
        self.contexts.clear()
        self.stats.clear()
        self.observations = 0
        self._epoch = None
        self._route = None
        self._visit = None

    def _enter_epoch(self, epoch):
        if self._epoch != epoch:
            self.reset()
            self._epoch = epoch

    def wait(self, anchor: WaitAnchor) -> tuple[Candidate, ...]:
        """Finish any previous execution interval, then open this actual wait."""
        self._enter_epoch(anchor.epoch)
        previous = self._visit
        if previous is not None:
            if previous.anchor == anchor:
                return previous.offered
            if previous.running:
                self._commit(previous)
        # A resolved route separates the paths into the same actual wait.
        context = (anchor.position, self._route)
        history = self.contexts.get(context)
        offered = ()
        if history is not None:
            self.contexts.move_to_end(context)
            # A candidate must appear on a majority of completed executions.
            offered = tuple(Candidate(name, frequency, history.visits)
                            for name, frequency in history.resources.most_common()
                            if frequency * 2 > history.visits)
        self.stats["hits" if offered else "fallbacks"] += 1
        self.stats["candidates"] += len(offered)
        self._visit = _Visit(anchor, context, offered)
        return offered

    def resume(self, epoch):
        """A real tag request after a wait resumes its resource observations."""
        self._enter_epoch(epoch)
        if self._visit is not None:
            self._visit.running = True

    def branch(self, epoch, decision):
        """Observe the scalar identity of a decision made by real execution."""
        self._enter_epoch(epoch)
        if decision is not None:
            self._route = decision
        if self._visit is not None:
            self._visit.branched = True

    def cancel_visit(self):
        """Discard an incomplete interval while retaining prior observations."""
        self._visit = None

    def observe_resource(self, epoch, name):
        """Register only names produced by a real resource call."""
        if epoch != self._epoch:
            self._enter_epoch(epoch)
            return
        visit = self._visit
        if visit is None or not visit.running:
            return
        if not isinstance(name, str) or not name or len(name) > 512:
            return
        # Once the bounded set fills, drop additional unknown names. A known
        # candidate can still be checked against actual resource calls.
        if len(visit.observed) < self.max_resources or any(
                name == candidate.name for candidate in visit.offered):
            visit.observed.add(name)
        if (not visit.branched and len(visit.eligible) < self.max_resources
                and not any(char in name for char in ":>?*")
                and all(part not in ("", ".", "..") for part in name.replace("\\", "/").split("/"))):
            visit.eligible.add(name)

    def _commit(self, visit):
        context = visit.context
        history = self.contexts.pop(context, None)
        if history is None:
            history = _History()
        self.observations -= history.observations
        history.visits += 1
        # Sorting the bounded set keeps frequency ties stable across processes.
        history.resources.update(sorted(visit.eligible))
        history.resources = Counter(dict(history.resources.most_common(self.max_resources)))
        while history.observations > self.max_observations:
            history.age()
        self.contexts[context] = history
        self.observations += history.observations
        while len(self.contexts) > self.max_contexts or self.observations > self.max_observations:
            _, oldest = self.contexts.popitem(last=False)
            self.observations -= oldest.observations

        self.stats["completed"] += 1
        self.stats["actual_resources"] += len(visit.observed)
        self.stats["branch_resources"] += len(visit.observed - visit.eligible)
        matched = sum(candidate.name in visit.observed for candidate in visit.offered)
        self.stats["matched"] += matched
        self.stats["unused"] += len(visit.offered) - matched

    def snapshot(self):
        return {**self.stats, "generation": self.generation, "contexts": len(self.contexts),
                "observations": self.observations}
