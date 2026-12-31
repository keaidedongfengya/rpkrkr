"""Source layout and demand-loaded KS body blocks."""

import codecs
import io
import re
import sys
import tempfile
import zlib
from array import array
from bisect import bisect_right
from collections import OrderedDict
from collections.abc import Sequence
from concurrent.futures import Future
from itertools import count
from threading import Lock, RLock, get_ident
from weakref import WeakSet, WeakValueDictionary, finalize


_NEWLINE = re.compile(r"\r\n|\r|\n")
_LINE_TAG = re.compile(r"@([A-Za-z_][A-Za-z0-9_]{0,63})")
_INLINE_TAG = re.compile(r"\[\[|\[[ \t\r\f\v]*(\w{1,64})")
_FIRST_TEXT = re.compile(r"\S")
_STATIC_COMMAND = re.compile(r"(?:\[|@)([a-zA-Z]+)(?=\s|\]|$)")
_STATIC_ATTRIBUTE = re.compile(r"""\s+([\w]+)\s*=\s*("(?:[^"\x60]|\x60.)*"|'(?:[^'\x60]|\x60.)*'|[^\s\[\]'"]+)""")
_WAIT_TAGS = frozenset(("p", "l", "s", "wait", "delay", "wl", "wm", "ws", "wt",
                        "pause", "trans", "stoptrans", "click", "cm", "ct"))
CHOICE_TAGS = frozenset(("link", "glink", "button", "select", "choice"))
_FLOW_TAGS = frozenset(("call", "jump", "return"))
_STRUCTURE_TAGS = frozenset(("if", "ignore", "elsif", "else", "endif", "endignore",
                             "iscript", "endscript", "macro", "endmacro", "macropop",
                             "erasemacro"))
_BOUNDARIES = _FLOW_TAGS | {"wait", "choice", "structure"}
_TAG_PRIORITY = dict.fromkeys(_STRUCTURE_TAGS, "structure")
_TAG_PRIORITY.update(dict.fromkeys(_WAIT_TAGS, "wait"))
_TAG_PRIORITY.update(dict.fromkeys(CHOICE_TAGS, "choice"))
_PRIORITY = {"command": 0, "structure": 1, "wait": 2, "choice": 3}
_MAX_BLOCK_LINES = 128
_MAX_BLOCK_CHARS = 64 * 1024
_SPOOL_BYTES = 128 * 1024
_PAGE_BYTES = 16 * 1024
_DEMAND_BLOCKS = 2
_DEMAND_BYTES = 256 * 1024
_SCENARIO_CACHE = OrderedDict()
_SCENARIO_CACHE_MAX = 8
_SCENARIO_CACHE_BYTES = 32 * 1024 * 1024
_SCENARIO_CACHE_LOCK = Lock()
_SCENARIO_LOADS = {}
_SCENARIO_LOOKUP = WeakValueDictionary()
_LIVE_SCENARIOS = WeakSet()
_VERSIONS = count(1)
_CACHE_GENERATION = 0
EMPTY_INDEX = {"version": 0, "labels": (), "nodes": (), "starts": ()}


def _source_lines(text):
    """Yield the same lines as the eager splitter without a normalized copy."""
    start = 0
    if "\r" not in text:
        while True:
            end = text.find("\n", start)
            if end < 0:
                break
            yield start, text[start:end].lstrip("\t")
            start = end + 1
        if start < len(text) or not text:
            yield start, text[start:].lstrip("\t")
        return
    for newline in _NEWLINE.finditer(text):
        yield start, text[start:newline.start()].lstrip("\t")
        start = newline.end()
    if start < len(text) or not text:
        yield start, text[start:].lstrip("\t")


def _static_tags(line):
    if not line or line[0] in ";*":
        return ()
    match = _LINE_TAG.match(line) if line[0] == "@" else None
    names = [match[1].lower()] if match else []
    pos = line.find("[")
    if pos >= 0 and line.startswith("[[", pos):
        pos = line.find("[", pos + 2)
    if pos < 0:
        return tuple(names)
    for match in _INLINE_TAG.finditer(line, pos):
        if match[1]:
            names.append(match[1].lower())
            if len(names) >= 32:
                break
    return tuple(names)


def _node_kind(tags, label, line):
    if label:
        return "label"
    if tags:
        kind = "command"
        for tag in tags:
            if tag in _FLOW_TAGS:
                return tag
            candidate = _TAG_PRIORITY.get(tag, "command")
            if _PRIORITY[candidate] > _PRIORITY[kind]:
                kind = candidate
        return kind
    if line and line[0].isspace():
        first = _FIRST_TEXT.search(line)
        line = first[0] if first is not None else ""
    return "text" if line and line[0] not in ";*@" else "line"


def _static_flow(line):
    """Describe a standalone, literal flow tag with no dynamic attribute access."""
    stripped = line.rstrip()
    command = _STATIC_COMMAND.match(stripped)
    if command is None:
        return None
    kind = command[1].lower()
    if kind not in _FLOW_TAGS and kind not in CHOICE_TAGS:
        return None
    if stripped.startswith("["):
        if not stripped.endswith("]"):
            return None
        stripped = stripped[:-1].rstrip()
    attributes = {}
    pos = command.end()
    while pos < len(stripped):
        match = _STATIC_ATTRIBUTE.match(stripped, pos)
        if match is None:
            return None
        name, value = match.groups()
        if value.startswith(('"', "'")):
            value = value[1:-1]
        attributes[name.lower()] = value
        pos = match.end()
    storage = attributes.get("storage", "")
    target = attributes.get("target", "")
    if any(value[0] in "&%" or "`" in value for value in (storage, target) if value):
        return None
    # An opaque call/branch cannot remove the fallback path.
    unconditional = "cond" not in attributes and "exp" not in attributes
    return kind, storage, target, unconditional


class _BlockStorage:
    """Independent compressed blocks from the original loader result."""

    def __init__(self, temporary):
        self.temporary = temporary
        self.stream = tempfile.SpooledTemporaryFile(max_size=_SPOOL_BYTES) if temporary else io.BytesIO()
        self.close = finalize(self, self.stream.close)
        self.ranges = []
        self.pages = []
        self.pending = bytearray()
        self.read_page = None
        self.bytes = 0

    def append(self, lines):
        first = lines[0]
        if len(first) > _MAX_BLOCK_CHARS:
            # A single source line can be much larger than the ordinary block.
            self.finish()
            start = self.bytes
            compressor = zlib.compressobj(1)
            for pos in range(0, len(first), _MAX_BLOCK_CHARS):
                self._write(compressor.compress(first[pos:pos + _MAX_BLOCK_CHARS].encode(
                    "utf-8", "surrogatepass")))
            self._write(compressor.flush())
            self.ranges.append((-1, start, self.bytes - start))
            return

        text = first if len(lines) == 1 else "\n".join(lines)
        data = text.encode("utf-8", "surrogatepass")
        if self.pending and len(self.pending) + len(data) > _PAGE_BYTES:
            self.finish()
        start = len(self.pending)
        self.ranges.append((len(self.pages), start, len(data)))
        self.pending.extend(data)

    def finish(self):
        # Compress adjacent blocks together while keeping independent source
        # ranges for demand decoding. A page never crosses an oversized line.
        if not self.pending:
            if not self.ranges or self.ranges[-1][0] != len(self.pages):
                return
        data = self.pending
        compressed = False
        if len(data) >= 512:
            encoded = zlib.compress(data, 1, 12)
            if len(encoded) < len(data):
                data, compressed = encoded, True
        self.pages.append((self.bytes, len(data), compressed))
        self._write(data)
        self.pending.clear()

    def _write(self, data):
        self.stream.write(data)
        self.bytes += len(data)

    def read(self, block):
        page, start, length = self.ranges[block]
        if page < 0:
            return (self._read_large(start, length),)
        if self.read_page is None or self.read_page[0] != page:
            offset, byte_count, compressed = self.pages[page]
            self.stream.seek(offset)
            payload = self.stream.read(byte_count)
            if compressed:
                payload = zlib.decompress(payload)
            # A large ordinary block can be up to four bytes per character.
            # Retain only its decoded demand entry after returning.
            if len(payload) <= _PAGE_BYTES:
                self.read_page = page, payload
        else:
            payload = self.read_page[1]
        data = payload[start:start + length]
        return tuple(data.decode("utf-8", "surrogatepass").split("\n"))

    def _read_large(self, offset, length):
        inflater = zlib.decompressobj()
        decoder = codecs.getincrementaldecoder("utf-8")("surrogatepass")
        parts = []
        self.stream.seek(offset)
        while length:
            data = self.stream.read(min(length, _MAX_BLOCK_CHARS))
            if not data:
                raise OSError("Truncated scenario block")
            length -= len(data)
            while data:
                parts.append(decoder.decode(inflater.decompress(data, _MAX_BLOCK_CHARS)))
                data = inflater.unconsumed_tail
        if not inflater.eof:
            raise OSError("Truncated compressed scenario block")
        parts.append(decoder.decode(inflater.flush(), final=True))
        return "".join(parts)

    @property
    def medium(self):
        return "file" if self.temporary and self.bytes > _SPOOL_BYTES else "memory"

class ScenarioLines(Sequence):
    """Immutable line sequence with a sparse layout and a bounded demand cache."""

    def __init__(self, text, *, eager_lines=None, temporary=True, story_window=True):
        self.eager_lines = eager_lines
        self.eager_bytes = 0 if eager_lines is None else (
            sys.getsizeof(eager_lines) + sum(sys.getsizeof(line) for line in eager_lines))
        self.body = None
        self.source = None
        self.offsets = array("Q")
        if eager_lines is None:
            try:
                self.body = _BlockStorage(temporary)
            except (OSError, MemoryError):
                self.source = text
        self.demand = OrderedDict()
        self._lock = RLock()
        self.window_body = {}
        self.window_bytes = 0
        self.story_flows = {}
        self.block_sizes = []
        self._story_window = story_window
        self.demand_bytes = 0
        self.materializations = 0
        self.evictions = 0
        self.invalid_label_line = None
        self.label_counts = {}
        self.label_lines = {}
        self.label_aliases = {}
        self.label_starts = ()

        try:
            source = _source_lines(text) if eager_lines is None else enumerate(eager_lines)
            self._build(source, text)
            if self.source is None:
                self.offsets = ()
        except BaseException:
            if self.body is not None:
                self.body.close()
            raise

    def _label(self, line, number, previous):
        name, _, page = line[1:].partition("|")
        name = name or previous
        if not name:
            if self.invalid_label_line is None:
                self.invalid_label_line = number
            return "", "", previous
        previous = name
        occurrence = self.label_counts.get(name, 0) + 1
        self.label_counts[name] = occurrence
        if occurrence > 1:
            name = "%s:%d" % (name, occurrence)
        self.label_lines[name] = number
        self.label_aliases[number] = name
        return name, page.strip(), previous

    def _build(self, lines, text):
        labels = []
        nodes = []
        block = []
        chars = 0
        start = 0
        active_label = previous = ""
        node_tags = ()
        node_kind = "line"
        self.line_count = 0
        conditions = 0
        macro = False
        script = False

        def finish(end, offset):
            nodes.append({"id": len(nodes), "start": start, "end": end,
                          "kind": node_kind, "tags": node_tags, "label": active_label})
            if self.body is not None:
                try:
                    self.body.append(block)
                except (OSError, MemoryError):
                    self.source = text
                    self.body.close()
                    self.body = None
            self.offsets.append(offset)
            self.block_sizes.append(chars * 4 + 96 * (end - start))

        for number, (offset, line) in enumerate(lines):
            label = page = ""
            if line.startswith("*") and len(line) >= 2:
                label, page, previous = self._label(line, number, previous)
            tags = _static_tags(line)
            kind = _node_kind(tags, label, line)
            if number > start and (label or kind in _BOUNDARIES
                                   or number - start >= _MAX_BLOCK_LINES
                                   or chars + len(line) + 1 > _MAX_BLOCK_CHARS):
                finish(number, offset)
                start = number
                block.clear()
                chars = 0

            if label:
                active_label = label
                labels.append({"name": label, "line": number, "page": page})
            if self._story_window and kind in _BOUNDARIES:
                if line in ("[iscript]", "[iscript]\\", "@iscript"):
                    script = True
                elif line in ("[endscript]", "[endscript]\\", "@endscript"):
                    script = False
                elif not script and kind == "structure":
                    for tag in tags:
                        if tag in ("if", "ignore"):
                            conditions += 1
                        elif tag in ("endif", "endignore"):
                            conditions = max(0, conditions - 1)
                        elif tag == "macro":
                            macro = True
                        elif tag == "endmacro":
                            macro = False
                elif not script and not macro and (kind in _FLOW_TAGS or kind == "choice"):
                    flow = _static_flow(line)
                    if flow is not None:
                        tag, storage, target, unconditional = flow
                        hints = self.story_flows.setdefault(active_label, [])
                        if len(hints) < 60:
                            hints.append((tag, storage, target, unconditional and conditions == 0))
            if number == start:
                node_kind, node_tags = kind, tags
            elif tags and not node_tags:
                node_tags = tags
                if node_kind == "line":
                    node_kind = kind
            if self.body is not None:
                block.append(line)
            chars += len(line) + 1
            self.line_count = number + 1

        if self.line_count > start:
            finish(self.line_count, len(text))
        if self.body is not None:
            try:
                self.body.finish()
            except (OSError, MemoryError):
                self.source = text
                self.body.close()
                self.body = None
        self.label_starts = tuple(self.label_aliases)
        self.index = {"version": next(_VERSIONS), "labels": tuple(labels),
                      "nodes": tuple(nodes), "starts": tuple(node["start"] for node in nodes)}

    def __len__(self):
        return self.line_count

    def node_at(self, line):
        return bisect_right(self.index["starts"], line) - 1 if 0 <= line < len(self) else -1

    def label_at(self, line):
        index = bisect_right(self.label_starts, line) - 1
        return self.label_aliases[self.label_starts[index]] if index >= 0 else ""

    def label_after(self, label):
        line = self.label_lines.get(label, -1)
        index = bisect_right(self.label_starts, line)
        if index < len(self.label_starts):
            return self.label_aliases[self.label_starts[index]]
        return None

    def linear_labels(self, label, limit):
        """Return a bounded run of distinct physical fallthrough labels, or None."""
        if len(self.label_lines) != len(self.label_starts):
            # A literal suffix can collide with one generated for a repeat.
            return None
        line = self.label_lines.get(label)
        if line is None:
            return None
        start = bisect_right(self.label_starts, line) - 1
        labels = tuple(map(self.label_aliases.__getitem__, self.label_starts[start:start + limit]))
        if self.story_flows and not self.story_flows.keys().isdisjoint(labels):
            return None
        return labels

    def __getitem__(self, line):
        if isinstance(line, slice):
            return [self[index] for index in range(*line.indices(len(self)))]
        if line < 0:
            line += len(self)
        if self.eager_lines is not None:
            if not 0 <= line < len(self):
                raise IndexError(line)
            return self.eager_lines[line]
        node_id = self.node_at(line)
        if node_id < 0:
            raise IndexError(line)
        return self.materialize(node_id)[line - self.index["starts"][node_id]]

    def materialize(self, node_id):
        node = self.index["nodes"][node_id]
        if self.eager_lines is not None:
            return tuple(self.eager_lines[node["start"]:node["end"]])
        with self._lock:
            pinned = self.window_body.get(node_id)
            if pinned is not None:
                return pinned[0]
            entry = self.demand.get(node_id)
            if entry is not None:
                self.demand.move_to_end(node_id)
                return entry[0]

            try:
                lines = self._read(node_id)
            except MemoryError:
                if self.body is not None:
                    self.body.read_page = None
                if not self.demand:
                    raise
                while self.demand:
                    self._evict(next(iter(self.demand)))
                lines = self._read(node_id)
            self.materializations += 1
            size = sys.getsizeof(lines) + sum(sys.getsizeof(line) for line in lines)
            # Sequential character parsing may need one oversized source line.
            # Drop it when another block is requested.
            while self.demand and (len(self.demand) >= _DEMAND_BLOCKS
                                   or self.demand_bytes + size > _DEMAND_BYTES):
                self._evict(next(iter(self.demand)))
            try:
                self.demand[node_id] = (lines, size)
            except MemoryError:
                return lines
            self.demand_bytes += size
            return lines

    def _read(self, node_id):
        if self.body is not None:
            return self.body.read(node_id)
        start = self.offsets[node_id - 1] if node_id else 0
        return tuple(line for _, line in _source_lines(self.source[start:self.offsets[node_id]]))

    def _evict(self, node_id):
        _, size = self.demand.pop(node_id)
        self.demand_bytes -= size
        self.evictions += 1

    def release_label(self, label):
        with self._lock:
            for node_id in tuple(self.demand):
                if self.index["nodes"][node_id]["label"] == label:
                    self._evict(node_id)

    def warm_label(self, label, remaining):
        """Pin up to two initial blocks within the caller's window budget."""
        if self.eager_lines is not None:
            return (), 0
        first = self.node_at(self.label_lines.get(label, 0))
        warmed = []
        reserved = 0
        with self._lock:
            for node in range(first, min(first + 2, len(self.block_sizes))):
                if node < 0 or self.index["nodes"][node]["label"] != label:
                    break
                maximum = self.block_sizes[node]
                if maximum > remaining - reserved or maximum > _DEMAND_BYTES:
                    break
                old = self.window_body.get(node)
                if old is not None:
                    lines, size, references = old
                    if size > remaining - reserved:
                        break
                    self.window_body[node] = (lines, size, references + 1)
                else:
                    demand = self.demand.get(node)
                    if demand is None:
                        try:
                            lines = self._read(node)
                        except (MemoryError, OSError, zlib.error):
                            break
                        self.materializations += 1
                        size = sys.getsizeof(lines) + sum(sys.getsizeof(line) for line in lines)
                    else:
                        lines, size = demand
                    if size > remaining - reserved or size > _DEMAND_BYTES:
                        break
                    self.window_body[node] = (lines, size, 1)
                    if demand is not None:
                        del self.demand[node]
                        self.demand_bytes -= size
                    self.window_bytes += size
                warmed.append(node)
                reserved += size
        return tuple(warmed), reserved

    def release_window(self, nodes):
        with self._lock:
            for node in nodes:
                entry = self.window_body.get(node)
                if entry is None:
                    continue
                lines, size, references = entry
                if references == 1:
                    del self.window_body[node]
                    self.window_bytes -= size
                    self.evictions += 1
                else:
                    self.window_body[node] = (lines, size, references - 1)

    def clear_demand(self):
        with self._lock:
            if self.body is not None:
                self.body.read_page = None
            self.evictions += len(self.demand) + len(self.window_body)
            self.demand.clear()
            self.window_body.clear()
            self.demand_bytes = 0
            self.window_bytes = 0

    def stats(self):
        if self.eager_lines is None:
            with self._lock:
                blocks = len(self.demand)
                lines = sum(len(entry[0]) for entry in self.demand.values())
                size = self.demand_bytes
                window_blocks = len(self.window_body)
                window_bytes = self.window_bytes
                page = self.body.read_page if self.body is not None else None
                page_bytes = len(page[1]) if page is not None else 0
            backing_bytes, backing_medium = self.backing()
        else:
            blocks = len(self.index["nodes"])
            lines = len(self.eager_lines)
            size = self.eager_bytes
            page_bytes = 0
            window_blocks = window_bytes = 0
            backing_bytes, backing_medium = 0, "none"
        return {"version": self.index["version"], "totalBlocks": len(self.index["nodes"]),
                "totalLines": len(self), "residentBlocks": blocks, "residentLines": lines,
                "residentBodyBytes": size, "backingBytes": backing_bytes,
                "readPageBytes": page_bytes,
                "windowBlocks": window_blocks, "windowBodyBytes": window_bytes,
                "backingMedium": backing_medium, "materializations": self.materializations,
                "evictions": self.evictions}

    def memory_bytes(self):
        index_bytes = (384 * (len(self.index["nodes"]) + len(self.index["labels"]))
                       + 32 * len(self.label_aliases))
        if self.eager_lines is not None:
            return index_bytes + self.eager_bytes
        backing_bytes, medium = self.backing()
        read_bytes = 0
        if self.body is not None:
            page = self.body.read_page
            if page is not None:
                read_bytes = len(page[1])
        return (index_bytes + self.demand_bytes + self.window_bytes + read_bytes
                + 120 * len(self.index["nodes"]) + 80 * sum(map(len, self.story_flows.values()))
                + (backing_bytes if medium != "file" else 0))

    def backing(self):
        if self.body is not None:
            return self.body.bytes, self.body.medium
        if self.source is not None:
            return sys.getsizeof(self.source), "source"
        return 0, "none"

    def retained_bytes(self):
        size, medium = self.backing()
        return self.memory_bytes() + (size if medium == "file" else 0)


def cached_scenario(loader, name, cached_blocks, temporary, story_window):
    key = (id(loader), name, cached_blocks, temporary, story_window)
    with _SCENARIO_CACHE_LOCK:
        return _SCENARIO_LOOKUP.get(key)


def scenario_generation():
    return _CACHE_GENERATION


def get_scenario(loader, name, cached_blocks, split_lines, *, temporary=True, story_window=True):
    key = (id(loader), name, cached_blocks, temporary, story_window)
    with _SCENARIO_CACHE_LOCK:
        scene = _SCENARIO_LOOKUP.get(key)
        if scene is not None:
            if key in _SCENARIO_CACHE:
                _SCENARIO_CACHE.move_to_end(key)
            return scene
        pending = _SCENARIO_LOADS.get(key)
        if pending is None:
            owner, future = get_ident(), Future()
            _SCENARIO_LOADS[key] = (owner, future)
    if pending is not None:
        owner, future = pending
        if owner == get_ident():
            raise RuntimeError("Recursive scenario load: %s" % name)
        return future.result()

    try:
        text = loader(name)
        if text is not None:
            eager_lines = None if cached_blocks else split_lines(text)
            scene = ScenarioLines(text, eager_lines=eager_lines, temporary=temporary,
                                  story_window=story_window)
            # Keep loader identity valid while this version can be looked up.
            scene.loader = loader
        with _SCENARIO_CACHE_LOCK:
            if scene is not None:
                _LIVE_SCENARIOS.add(scene)
            running = _SCENARIO_LOADS.get(key)
            if running is not None and running[1] is future and scene is not None:
                _SCENARIO_LOOKUP[key] = scene
                _SCENARIO_CACHE[key] = scene
                while (len(_SCENARIO_CACHE) > _SCENARIO_CACHE_MAX
                       or sum(item.retained_bytes() for item in _SCENARIO_CACHE.values())
                       > _SCENARIO_CACHE_BYTES):
                    _SCENARIO_CACHE.popitem(last=False)
        future.set_result(scene)
        return scene
    except BaseException as exc:
        future.set_exception(exc)
        raise
    finally:
        with _SCENARIO_CACHE_LOCK:
            running = _SCENARIO_LOADS.get(key)
            if running is not None and running[1] is future:
                del _SCENARIO_LOADS[key]


def clear_scenario_cache():
    global _CACHE_GENERATION
    with _SCENARIO_CACHE_LOCK:
        _CACHE_GENERATION += 1
        scenarios = tuple(_LIVE_SCENARIOS)
        _SCENARIO_LOOKUP.clear()
        _SCENARIO_LOADS.clear()
        _SCENARIO_CACHE.clear()
    for scene in scenarios:
        scene.clear_demand()


def scenario_memory_bytes():
    with _SCENARIO_CACHE_LOCK:
        scenarios = tuple(_LIVE_SCENARIOS)
    return sum(scene.memory_bytes() for scene in scenarios)
