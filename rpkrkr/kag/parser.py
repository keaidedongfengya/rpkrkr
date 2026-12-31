# -*- coding: utf-8 -*-
r"""Incremental parser for KiriKiri's KAG scenario format.

Recognizes line commands, inline tags, labels, continuation lines, and
ordinary text. It also expands macros and processes conditional tags.
The upstream KAGParser.cpp documents the original parsing rules.
"""

import os
import re
import sys
from bisect import bisect_right
from collections import OrderedDict, deque

from .scenario import (
    CHOICE_TAGS as _CHOICE_TAGS,
    EMPTY_INDEX,
    ScenarioLines,
    clear_scenario_cache,
    get_scenario,
    scenario_generation,
    scenario_memory_bytes,
)
from .story_runtime import StoryRuntime

__all__ = ["KAGParser", "KAGSyntaxError", "clear_scenario_cache"]


class KAGSyntaxError(Exception):
    def __init__(self, message, line=0, storage=""):
        self.line = line
        self.storage = storage
        super().__init__("%s:%d: %s" % (storage or "<kag>", line + 1, message))


_WS = " \t\r\f\v"

#: Special control tags from KAGParser.cpp.
_SPECIAL_TAGS = frozenset((
    "if", "ignore", "endif", "endignore", "else", "elsif",
    "emb", "macro", "endmacro", "macropop", "erasemacro",
    "jump", "call", "return",
))

_SCRIPT_BEGIN = ("[iscript]", "[iscript]\\", "@iscript")
_SCRIPT_END = ("[endscript]", "[endscript]\\", "@endscript")

class _RuntimeStoryGraph:
    """Bounded observation graph kept outside parser save state."""

    def __init__(self, max_nodes=4096, max_edges=8192, label_window=30):
        self.max_nodes = int(max_nodes)
        self.max_edges = int(max_edges)
        self.label_window_limit = int(label_window)
        self.generation = 0
        self.nodes = OrderedDict()
        self.edges = OrderedDict()
        # Store one edge directly, a short list, or a dict for a busy node.
        self._incident = {}
        self.label_window = deque(maxlen=self.label_window_limit)
        self.current = None

    def advance_generation(self):
        self.generation += 1
        self.nodes.clear()
        self.edges.clear()
        self._incident.clear()
        self.label_window.clear()
        self.current = None
        return self.generation

    def _remember_node(self, key, node, storage):
        value = {
            "key": key,
            "storage": storage,
            "id": node.get("id"),
            "start": node.get("start"),
            "end": node.get("end"),
            "kind": node.get("kind"),
            "label": node.get("label") or "",
            "tags": tuple(node.get("tags") or ()),
        }
        self.nodes.pop(key, None)
        self.nodes[key] = value
        while len(self.nodes) > self.max_nodes:
            old, _ = self.nodes.popitem(last=False)
            incident = self._incident.pop(old, None)
            if isinstance(incident, tuple):
                incident = (incident,)
            for edge in incident or ():
                del self.edges[edge]
                other = edge[1] if edge[0] == old else edge[0]
                if other is not None and other != old:
                    self._forget_incident(other, edge)
        label = value["label"]
        if label:
            label_key = (storage, label)
            try:
                self.label_window.remove(label_key)
            except ValueError:
                pass
            self.label_window.append(label_key)

    def _edge(self, source, target, kind, target_info=None):
        if source is None:
            return
        if kind == "choice" and target_info is not None:
            storage, label = target_info["storage"], target_info["target"]
            choice = (storage, label) if isinstance(storage, str) and isinstance(label, str) else None
        else:
            choice = None
        key = (source, target, kind, choice)
        self._set_edge(key, target_info)
        while len(self.edges) > self.max_edges:
            oldest, _ = self.edges.popitem(last=False)
            self._forget_incident(oldest[0], oldest)
            if oldest[1] is not None and oldest[1] != oldest[0]:
                self._forget_incident(oldest[1], oldest)

    def _set_edge(self, key, target_info):
        if key in self.edges:
            self.edges[key] = target_info
            self.edges.move_to_end(key)
            return
        self.edges[key] = target_info
        source, target, _, _ = key
        self._remember_incident(source, key)
        if target is not None and target != source:
            self._remember_incident(target, key)

    def _remember_incident(self, node, key):
        edges = self._incident.get(node)
        if edges is None:
            self._incident[node] = key
        elif isinstance(edges, tuple):
            self._incident[node] = [edges, key]
        elif isinstance(edges, list):
            if len(edges) < 8:
                edges.append(key)
            else:
                # A busy branch can retain many edges to/from the same node.
                self._incident[node] = dict.fromkeys((*edges, key))
        else:
            edges[key] = None

    def _forget_incident(self, node, key):
        edges = self._incident[node]
        if isinstance(edges, tuple):
            del self._incident[node]
            return
        if isinstance(edges, list):
            edges.remove(key)
            if len(edges) == 1:
                self._incident[node] = edges[0]
            return
        del edges[key]
        if len(edges) == 4:
            self._incident[node] = list(edges)
        elif sys.getsizeof(edges) > 64 + 64 * len(edges):
            # Compact when edge churn leaves a formerly busy dict sparse.
            # The size threshold only affects storage, never edge membership.
            self._incident[node] = dict(edges)

    def observe(self, storage, node, tag):
        if not node:
            return
        node_key = (storage or "", node.get("version", 0), node.get("id"))
        self._remember_node(node_key, node, storage or "")
        previous = self.current
        if previous is not None and previous != node_key:
            self._edge(previous, node_key, "next")

        tagname = str(tag.get("tagname", "")).lower() if tag else ""
        target = None
        if tag:
            target = tag.get("target") or tag.get("label")
        target_storage = tag.get("storage") if tag else None
        target_info = None
        if target is not None or target_storage:
            target_info = {
                "storage": target_storage or "",
                "target": target or "",
            }
        if tagname in ("jump", "call", "return"):
            self._edge(node_key, None, tagname, target_info)
        elif tagname in _CHOICE_TAGS:
            self._edge(node_key, None, "choice", target_info)
        self.current = node_key

    def transfer(self, source_storage, source_node, target_storage, target_node, kind):
        if source_node is None or target_node is None:
            return
        source = source_storage, source_node["version"], source_node["id"]
        target = target_storage, target_node["version"], target_node["id"]
        self._remember_node(source, source_node, source_storage)
        self._remember_node(target, target_node, target_storage)
        self._edge(source, target, kind, {
            "storage": target_storage, "target": target_node["label"]})
        self.current = target

    def snapshot(self):
        return {
            "generation": self.generation,
            "current": self.current,
            "labelWindow": tuple(self.label_window),
            "nodes": tuple(dict(value, tags=tuple(value["tags"]))
                         for value in self.nodes.values()),
            "edges": tuple({"source": source, "target": target, "kind": kind,
                            "targetInfo": info, "generation": self.generation}
                           for (source, target, kind, _), info in self.edges.items()),
        }


def scenario_cache_bytes(parser):
    """Estimate the resident scenario and observation data for admission control."""
    result = scenario_memory_bytes()
    if parser is not None:
        graph = parser._runtime_graph
        result += 512 * len(graph.nodes) + 512 * len(graph.edges) + 256 * len(graph.label_window)
        result += sys.getsizeof(parser.cur_line_str)
    return result


class KAGParser:
    """Parse a scenario incrementally, yielding one KAG tag at a time."""

    def __init__(self, loader=None, evaluator=None, *, scenario_blocks=True,
                 scenario_temporary=True, story_window=True):
        """Accept a loader for decoded scenario text and an evaluator for TJS expressions."""
        self.loader = loader
        self.evaluator = evaluator

        self.scenario_blocks = scenario_blocks
        self.scenario_temporary = scenario_temporary
        self.story_window = bool(story_window and scenario_blocks)
        self.lines = ()
        self.label_cache = {}
        self.label_lines = {}
        self.label_aliases = {}
        self._scenario_index = EMPTY_INDEX
        self._runtime_graph = _RuntimeStoryGraph()
        self._story = StoryRuntime(scenario_temporary) if self.story_window else None
        self._runtime_position = None
        self._runtime_origin = None
        self._navigation_source = None
        self.runtime_wait_serial = 0
        self.runtime_wait_position = None
        self.runtime_transfer_serial = 0
        self.runtime_learning = None
        self.storage_name = ""
        self.storage_short = ""
        self._loaded_scenario_generation = -1

        self.cur_line = 0
        self.cur_pos = 0
        self.cur_line_str = ""
        self.line_buffer = ""
        self.line_buffer_using = False

        self.label = ""
        self.page = ""
        self.tag_line = 0

        self.macros = {}
        self.macro_args = []
        self.macro_arg_stack_base = 0
        self.call_stack = []

        self.exclude_level = -1
        self.if_level = 0
        self.exclude_stack = []
        self.if_executed_stack = []

        self.recording_macro = False
        self.recording_name = ""
        self.recording_str = ""

        self.interrupted = False
        self.ignore_cr = False
        self.process_special_tags = True
        self.debug_level = 0
        self._jumped = False

    # ==================================================================
    # ==================================================================

    def _ch(self, pos=None):
        s = self.cur_line_str
        i = self.cur_pos if pos is None else pos
        return s[i] if 0 <= i < len(s) else ""

    def _at_end(self, pos=None):
        return self._ch(pos) == ""

    def _error(self, msg):
        raise KAGSyntaxError(msg, self.tag_line or self.cur_line, self.storage_name)

    @staticmethod
    def _is_ws(c):
        # An empty string matches Python's membership test, so check the end explicitly.
        return c != "" and c in _WS

    # ==================================================================
    # Scenario loading.
    # ==================================================================

    def load_scenario(self, name, *, _track=True):
        source = self._navigation_position() if _track else None
        generation = scenario_generation()
        same_storage = (self.storage_name == name and bool(self.lines)
                        and self._loaded_scenario_generation == generation)
        if same_storage:
            lines = self.lines
        else:
            script = self.on_scenario_load(name)
            if isinstance(script, str):
                eager = None if self.scenario_blocks else self._split_lines(script)
                lines = ScenarioLines(script, eager_lines=eager, temporary=self.scenario_temporary,
                                      story_window=self.story_window)
            else:
                if self.loader is None:
                    raise KAGSyntaxError("没有提供脚本加载器", 0, name)
                lines = get_scenario(self.loader, name, self.scenario_blocks, self._split_lines,
                                     temporary=self.scenario_temporary, story_window=self.story_window)
        if lines is None:
            raise KAGSyntaxError("找不到脚本", 0, name)
        if not lines:
            raise KAGSyntaxError("脚本为空", 0, name)
        if lines.invalid_label_line is not None:
            raise KAGSyntaxError("第一个标签不能省略名字", lines.invalid_label_line, name)

        self.storage_name = name
        self.storage_short = name.replace("\\", "/").rsplit("/", 1)[-1]
        self.lines = lines
        self._loaded_scenario_generation = generation
        self.label_cache = lines.label_counts
        self.label_lines = lines.label_lines
        self.label_aliases = lines.label_aliases
        self._scenario_index = lines.index
        if self._runtime_graph.generation == 0:
            self._runtime_graph.advance_generation()

        # Preserve the call stack when loading a scenario from a call tag.
        self.break_condition_and_macro()
        self.cur_line = self.cur_pos = 0
        self.cur_line_str = ""
        if not same_storage:
            self.label = ""
            self.page = ""
        self.tag_line = 0
        self._navigation_source = source
        self._runtime_position = None
        self._runtime_origin = None
        self.runtime_wait_position = None
        if _track:
            self.runtime_transfer_serial += 1
        self.on_scenario_loaded(name)

    # Line splitting.

    @staticmethod
    def _split_lines(text):
        """Recognize CRLF, CR, and LF and discard leading tabs."""
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        raw = text.split("\n")

        # A trailing newline does not create a line.
        if raw and raw[-1] == "" and text.endswith("\n"):
            raw.pop()

        lines = []
        for line in raw:
            i = 0
            while i < len(line) and line[i] == "\t":
                i += 1
            lines.append(line[i:])
        return lines

    def _nearest_label(self, start):
        """Return the nearest label at or before the given line."""
        if self.lines:
            label_starts = self.lines.label_starts
            index = bisect_right(label_starts, start) - 1
            if index >= 0:
                line = label_starts[index]
                return line, self.label_aliases[line]
        return -1, ""

    def clear(self):
        clear_scenario_cache()
        self.lines = ()
        self.storage_name = self.storage_short = self.cur_line_str = ""
        self.label_cache = {}
        self.label_lines = {}
        self.label_aliases = {}
        self._scenario_index = EMPTY_INDEX
        self.clear_call_stack()
        self.break_condition_and_macro()
        self.begin_runtime_generation()

    # ==================================================================
    # Saved parser state.
    # ==================================================================

    def store_state(self):
        """Serialize parser state in the format produced by KAGParser.Store."""
        return {
            "storageName": self.storage_name,
            "storageShortName": self.storage_short,
            "curLine": self.cur_line,
            "curPos": self.cur_pos,
            "lineBuffer": self.line_buffer,
            "lineBufferUsing": bool(self.line_buffer_using),
            "curLabel": self.label,
            "curPage": self.page,
            "tagLine": self.tag_line,
            "ExcludeLevel": self.exclude_level,
            "IfLevel": self.if_level,
            "ExcludeLevelStack": "".join(
                "%08x" % (v & 0xFFFFFFFF) for v in self.exclude_stack),
            "IfLevelExecutedStack": "".join(
                "1" if v else "0" for v in self.if_executed_stack),
            "macroArgStackBase": self.macro_arg_stack_base,
            "macroArgStackDepth": len(self.macro_args),
            "macros": dict(self.macros),
            "macroArgs": [dict(a) for a in self.macro_args],
            "callStack": [dict(f) for f in self.call_stack],
        }

    def restore_state(self, state):
        """Restore parser state from a saved dictionary."""
        if not state:
            return

        new_storage = state.get("storageName", self.storage_name)
        if (new_storage and self.loader is not None
                and (new_storage != self.storage_name or not self.lines)):
            self.load_scenario(new_storage)

        self.cur_line = int(state.get("curLine", 0))
        self.cur_pos = int(state.get("curPos", 0))
        self.line_buffer = state.get("lineBuffer", "")
        self.line_buffer_using = bool(state.get("lineBufferUsing", False))
        self.label = state.get("curLabel", "")
        self.page = state.get("curPage", "")
        self.tag_line = int(state.get("tagLine", 0))

        self.exclude_level = int(state.get("ExcludeLevel", -1))
        self.if_level = int(state.get("IfLevel", 0))
        self.exclude_stack = self._restore_int_stack(
            state.get("ExcludeLevelStack", ""))
        self.if_executed_stack = [
            c == "1" for c in state.get("IfLevelExecutedStack", "")]

        self.macro_args = [dict(a) for a in state.get("macroArgs") or ()]
        self.macro_arg_stack_base = int(
            state.get("macroArgStackBase", len(self.macro_args)))
        if state.get("macros") is not None:
            self.macros.clear()
            self.macros.update(state["macros"])
        self.call_stack = [dict(f) for f in state.get("callStack") or ()]
        self.recording_macro = False
        self.recording_name = ""
        self.recording_str = ""
        self.interrupted = False
        # Runtime observations belong to the current execution epoch and are
        # deliberately rebuilt after a restore.
        self.begin_runtime_generation()
        self._runtime_origin = self._position(self.tag_line)

        if self.line_buffer_using:
            self.cur_line_str = self.line_buffer
        elif 0 <= self.cur_line < len(self.lines):
            self.cur_line_str = self.lines[self.cur_line]
        else:
            self.cur_line_str = ""

    @staticmethod
    def _restore_int_stack(s):
        """Decode the original StoreIntStackToDic format of eight hex digits per entry."""
        out = []
        for i in range(0, len(s) - 7, 8):
            v = int(s[i:i + 8], 16)
            if v >= 0x80000000:
                v -= 0x100000000
            out.append(v)
        return out

    # ==================================================================
    # Label navigation.
    # ==================================================================

    def _find_label(self, name):
        """Return the line number for a label, or -1 if it is absent."""
        name = (name or "").lstrip("*")
        line = self.label_lines.get(name)
        if line is not None:
            return line

        # Try a case-insensitive lookup as a fallback.
        lower = name.lower()
        for label, index in self.label_lines.items():
            if label.lower() == lower:
                return index
        return -1

    def go_to_label(self, name, *, _track=True):
        source = self._navigation_position() if _track else None
        name = (name or "").lstrip("*")
        if not name:
            # An empty label returns to the start of the scenario.
            self.rewind()
            if _track:
                self._observe_runtime_transfer(source, "navigate")
            return
        line = self._find_label(name)
        if line < 0:
            raise KAGSyntaxError("标签不存在: *%s" % name, 0, self.storage_name)
        self.break_condition_and_macro()
        self.cur_line = line
        self.cur_pos = 0
        self.label = self.label_aliases[line]
        self.page = self.lines[line].partition("|")[2].strip()
        self.line_buffer_using = False
        self.cur_line_str = self.lines[line]
        if _track:
            self._observe_runtime_transfer(source, "navigate")

    def go_to_storage_and_label(self, storage, label, *, _track=True):
        source = self._navigation_position() if _track else None
        if storage:
            self.load_scenario(storage, _track=False)
        if label:
            self.go_to_label(label, _track=False)
        if _track and (storage or label):
            self._observe_runtime_transfer(source, "navigate")

    def push_call_stack(self):
        self.call_stack.append({
            "storage": self.storage_name,
            "label": self.label,
            "page": self.page,
            "line": self.cur_line,
            "pos": self.cur_pos,
            # The offset is relative to the expanded line when a macro makes the call.
            "line_buffer": self.line_buffer,
            "line_buffer_using": self.line_buffer_using,
            "macro_arg_stack_base": self.macro_arg_stack_base,
            "macro_arg_stack_depth": len(self.macro_args),
            "exclude_level": self.exclude_level,
            "if_level": self.if_level,
            "exclude_stack": list(self.exclude_stack),
            "if_executed_stack": list(self.if_executed_stack),
        })
        self.macro_arg_stack_base = len(self.macro_args)
        if self._story is not None:
            try:
                self._story.push(self.call_stack[-1], self._position(self.tag_line))
            except Exception:
                pass

    def pop_call_stack(self, storage, label):
        if not self.call_stack:
            self._error("return 时调用栈为空")

        frame = self.call_stack[-1]
        self.macro_arg_stack_base = frame["macro_arg_stack_depth"]
        del self.macro_args[self.macro_arg_stack_base:]

        if storage or label:
            self.go_to_storage_and_label(storage, label, _track=False)
        else:
            if self.storage_name != frame["storage"]:
                self.load_scenario(frame["storage"], _track=False)
            self.cur_line = frame["line"]
            self.cur_pos = frame["pos"]
            self.line_buffer = frame["line_buffer"]
            self.line_buffer_using = frame["line_buffer_using"]
            if self.line_buffer_using:
                self.cur_line_str = self.line_buffer
            else:
                self.cur_line_str = self.lines[self.cur_line] if self.cur_line < len(self.lines) else ""
            self.label = frame["label"]
            self.page = frame["page"]
            self.exclude_level = frame["exclude_level"]
            self.if_level = frame["if_level"]
            self.exclude_stack = frame["exclude_stack"]
            self.if_executed_stack = frame["if_executed_stack"]

        self.macro_arg_stack_base = frame["macro_arg_stack_base"]
        self.call_stack.pop()
        if self._story is not None:
            self._story.pop(frame)
        self.on_after_return()

    # ==================================================================
    # Line directives.
    # ==================================================================

    def skip_comment_or_label(self):
        """Consume comments, labels, and script blocks before the next content line."""
        self.cur_pos = 0

        while self.cur_line < len(self.lines):
            line = self.lines[self.cur_line]

            if line.startswith(";"):
                self.cur_line += 1
                continue

            if line.startswith("*"):
                if self.recording_macro:
                    self._error("宏录制中不允许出现标签")
                body = line[1:]
                bar = body.find("|")
                if bar >= 0:
                    self.label = body[:bar].strip()
                    self.page = body[bar + 1:].strip()
                else:
                    self.label = body.strip()
                    self.page = ""
                self.label = self.label_aliases.get(self.cur_line, self.label)

                # Notify the owner when a label is encountered.
                self.on_label(self.label, self.page if bar >= 0 else None)

                self.cur_line += 1
                continue

            if line in _SCRIPT_BEGIN:
                if self.recording_macro:
                    self._error("宏录制中不允许出现 iscript")

                self.cur_line += 1
                script_start = self.cur_line
                script_lines = []
                while self.cur_line < len(self.lines):
                    p = self.lines[self.cur_line]
                    if p in _SCRIPT_END:
                        break
                    if self.exclude_level == -1:
                        script_lines.append(p)
                    self.cur_line += 1

                if self.cur_line >= len(self.lines):
                    self._error("iscript 块未闭合")

                # Pass the script block to the host for execution.
                if self.exclude_level == -1:
                    self.on_script("\r\n".join(script_lines), self.storage_short, script_start)
                self.cur_line += 1
                continue

            self.cur_line_str = line
            self.line_buffer_using = False
            return True

        return False

    # ==================================================================
    # Macros.
    # ==================================================================

    def push_macro_args(self, tag):
        self.macro_args.append(dict(tag))

    def pop_macro_args(self):
        if not self.macro_args:
            self._error("macropop 时宏参数栈为空")
        self.macro_args.pop()

    def get_macro_args(self):
        return self.macro_args[-1] if self.macro_args else None

    # ==================================================================
    # Callbacks for subclasses and the host.
    # ==================================================================

    def on_scenario_load(self, storage):
        """Allow the owner to return the text for a requested scenario."""

    def on_scenario_loaded(self, storage):
        """Notify the owner after the scenario is loaded or rewound."""

    def on_label(self, label, page):
        pass

    def on_script(self, script, storage="", line=0):
        pass

    def on_jump(self, tag):
        """Return false to prevent the jump."""
        return True

    def on_call(self, tag):
        return True

    def on_return(self, tag):
        return True

    def on_after_return(self):
        pass

    # ==================================================================
    # Expression evaluation.
    # ==================================================================

    def eval_expression(self, expr):
        if self.evaluator is None:
            return None
        return self.evaluator(expr)

    def _to_bool(self, v):
        if v is None:
            return False
        if isinstance(v, bool):
            return v
        if isinstance(v, (int, float)):
            return v != 0
        if isinstance(v, str):
            return len(v) > 0
        return True

    def _to_str(self, v):
        if v is None:
            return ""
        if isinstance(v, bool):
            return "true" if v else "false"
        if isinstance(v, float) and v == int(v):
            return str(int(v))
        return str(v)

    # ==================================================================
    # Tag scanning.
    # ==================================================================

    def get_next_tag(self):
        learning = self.runtime_learning
        if learning is not None:
            try:
                learning.begin_execution(self)
            except Exception:
                pass
        try:
            tag = self._get_next_tag()
        except Exception:
            if learning is not None:
                try:
                    learning.cancel_visit()
                except Exception:
                    pass
            raise
        if tag is not None:
            try:
                self.observe_runtime_tag(tag)
            except Exception:
                pass
        return tag

    def _get_next_tag(self):
        guard = 0
        last_pos = None
        stuck = 0

        while True:
            guard += 1
            if guard > 2_000_000:
                raise KAGSyntaxError("解析器迭代次数异常", self.cur_line, self.storage_name)

            pos = (self.cur_line, self.cur_pos, self.line_buffer_using)
            if pos == last_pos:
                stuck += 1
                if stuck > 200:
                    raise KAGSyntaxError(
                        "解析器在 %d:%d 处未前进（死循环）" % (self.cur_line, self.cur_pos),
                        self.cur_line, self.storage_name)
            else:
                stuck = 0
                last_pos = pos

            if self.interrupted:
                self.interrupted = False
                return {"tagname": "interrupt"}

            if self.cur_line >= len(self.lines):
                return None

            tagstartpos = self.cur_pos

            if not self.line_buffer_using and self.cur_pos == 0:
                if not self.skip_comment_or_label():
                    return None

            ch = self._ch()

            if not self.ignore_cr:
                # A trailing backslash continues onto the next line.
                if ch == "\\" and self._at_end(self.cur_pos + 1):
                    self.cur_line += 1
                    self.cur_pos = 0
                    self.line_buffer_using = False
                    continue

                # A trailing [p] also continues onto the next line.
                if ch == "" and self.cur_pos >= 3 and \
                        self.cur_line_str[self.cur_pos - 3:self.cur_pos] == "[p]":
                    self.cur_line += 1
                    self.cur_pos = 0
                    self.line_buffer_using = False
                    continue

                # Emit an r tag for an ordinary line break.
                if ch == "":
                    self.tag_line = self.cur_line
                    self.cur_line += 1
                    self.cur_pos = 0
                    self.line_buffer_using = False
                    if self.recording_macro:
                        self.recording_str += "[r eol=true]"
                    if not self.recording_macro and self.exclude_level == -1:
                        return {"tagname": "r", "eol": "true"}
                    continue

            if not self.line_buffer_using and self.cur_pos == 0 and \
                    self.cur_line_str[:1] == "@":
                ldelim = ""          # Line command ends at the end of the line.
            else:
                c = self._ch()
                if c != "[" or (c == "[" and self._ch(self.cur_pos + 1) == "["):
                    # Emit one ch tag per ordinary character.
                    self.tag_line = self.cur_line

                    if c == "":
                        self.cur_line += 1
                        self.cur_pos = 0
                        self.line_buffer_using = False
                        continue
                    if c == "\t":
                        self.cur_pos += 1
                        continue

                    if c != "\n":
                        tag = {"tagname": "ch", "text": c}
                        if self.recording_macro:
                            self.recording_str += "[[" if c == "[" else c
                    else:
                        tag = {"tagname": "r"}
                        if self.recording_macro:
                            self.recording_str += "[r]"

                    if self._ch() == "[":
                        self.cur_pos += 1
                    self.cur_pos += 1

                    if not self.recording_macro and self.exclude_level == -1:
                        return tag
                    continue

                ldelim = "]"

            tag = {}
            condition = True
            self.tag_line = self.cur_line
            tagstart = self.cur_pos
            self.cur_pos += 1

            if self._at_end():
                self._error("标签不完整")

            while self._is_ws(self._ch()):
                self.cur_pos += 1
            if self._at_end():
                self._error("标签不完整")

            name_start = self.cur_pos
            while not self._at_end() and not self._is_ws(self._ch()) and self._ch() != ldelim:
                self.cur_pos += 1
            if name_start == self.cur_pos:
                self._error("标签名为空")

            tagname = self.cur_line_str[name_start:self.cur_pos].lower()
            tag["tagname"] = tagname

            tagkind = tagname if (self.process_special_tags and tagname in _SPECIAL_TAGS) \
                else "other"
            dynamic_target = False

            while True:
                while self._is_ws(self._ch()):
                    self.cur_pos += 1

                if self._ch() == ldelim:
                    ismacro = False
                    macrocontent = ""

                    if condition and self.exclude_level == -1:
                        if tagkind == "endmacro":
                            if not self.recording_macro:
                                self._error("endmacro 没有对应的 macro")
                            self.recording_macro = False
                            self.recording_str += "[macropop]"
                            self.macros[self.recording_name] = self.recording_str

                        if self.recording_macro:
                            if ldelim != "":
                                self.recording_str += self.cur_line_str[tagstart:self.cur_pos + 1]
                            else:
                                if self.cur_pos - tagstart >= 1:
                                    self.recording_str += "[" + \
                                        self.cur_line_str[tagstart + 1:self.cur_pos] + "]"
                            self._step_next(ldelim)
                            break

                        mc = self.macros.get(tagname)
                        if mc is not None:
                            ismacro = True
                            macrocontent = mc

                    if tagkind == "other" and not ismacro:
                        self._step_next(ldelim)
                        if condition and self.exclude_level == -1:
                            return tag
                        break

                    self._handle_special(tag, tagkind, ismacro, macrocontent,
                                         condition, ldelim, tagstart, tagstartpos, dynamic_target)
                    # Special tags can advance the parser and restart the outer loop.
                    if self._jumped:
                        self._jumped = False
                        break

                    self._step_next(ldelim)
                    break

                if self._at_end():
                    self._error("标签未闭合")

                # Expand all macro arguments with *.
                if self._ch() == "*":
                    if not self.recording_macro:
                        args = self.get_macro_args()
                        if args:
                            tag.update(args)
                        tag["tagname"] = tagname
                    self.cur_pos += 1
                    while self._is_ws(self._ch()):
                        self.cur_pos += 1
                    continue

                an_start = self.cur_pos
                while not self._at_end() and not self._is_ws(self._ch()) and \
                        self._ch() != "=" and self._ch() != ldelim:
                    self.cur_pos += 1
                attribname = self.cur_line_str[an_start:self.cur_pos].lower()

                while self._is_ws(self._ch()):
                    self.cur_pos += 1

                entity = False
                macroarg = False
                value = ""

                if self._ch() != "=":
                    value = "true"
                else:
                    self.cur_pos += 1
                    if self._at_end():
                        self._error("属性值缺失")
                    while self._is_ws(self._ch()):
                        self.cur_pos += 1
                    if self._at_end():
                        self._error("属性值缺失")

                    if self._ch() == "&":
                        entity = True
                        self.cur_pos += 1
                    elif self._ch() == "%":
                        macroarg = True
                        self.cur_pos += 1

                    vdelim = ""
                    if self._ch() in ("\"", "'"):
                        vdelim = self._ch()
                        self.cur_pos += 1

                    vstart = self.cur_pos
                    while not self._at_end() and (
                            (self._ch() != vdelim) if vdelim else
                            (self._ch() != ldelim and not self._is_ws(self._ch()))):
                        if self._ch() == "`":
                            self.cur_pos += 1
                            if self._at_end():
                                self._error("反引号转义不完整")
                        self.cur_pos += 1

                    if ldelim != "" and self._at_end():
                        self._error("标签未闭合")

                    value = self.cur_line_str[vstart:self.cur_pos]
                    if vdelim:
                        self.cur_pos += 1

                    # Remove backtick escapes.
                    if value:
                        if not entity and value.startswith("&"):
                            entity = True
                            value = value[1:]
                        if not macroarg and value.startswith("%"):
                            macroarg = True
                            value = value[1:]
                        value = value.replace("`", "")

                # Attribute evaluation.
                store = True
                if (not self.recording_macro and self.exclude_level == -1) or tagkind == "elsif":
                    if (self.runtime_learning is not None and (entity or macroarg)
                            and tagkind in ("jump", "call", "return")
                            and attribname in ("storage", "target")):
                        dynamic_target = True
                    if entity:
                        v = self.eval_expression(value)
                        # KAG scripts use === void to choose defaults, e.g. for
                        # [trans method="&mp.method" rule=%rule].
                        result = self._to_str(v) if v is not None else None
                    elif macroarg:
                        args = self.get_macro_args()
                        if args:
                            if "|" in value:
                                name, default = value.split("|", 1)
                                v = args.get(name)
                                result = default if v is None else self._to_str(v)
                            else:
                                v = args.get(value)
                                result = None if v is None else self._to_str(v)
                        else:
                            result = value
                    else:
                        result = value

                    if attribname == "cond":
                        condition = result is not None and self._to_bool(self.eval_expression(result))
                        self._observe_learning_condition(tagstart, condition)
                        store = False
                else:
                    result = value

                if store:
                    tag[attribname] = result

    def _step_next(self, ldelim):
        if ldelim == "":
            self.cur_line += 1
            self.cur_pos = 0
            self.line_buffer_using = False
        else:
            self.cur_pos += 1

    # ==================================================================
    # Special tags.
    # ==================================================================

    _jumped = False

    def _handle_special(self, tag, tagkind, ismacro, macrocontent,
                        condition, ldelim, tagstart, tagstartpos, dynamic_target=False):
        # if / ignore
        if tagkind in ("if", "ignore"):
            self.if_level += 1
            self.if_executed_stack.append(False)
            self.exclude_stack.append(self.exclude_level)

            if self.exclude_level == -1:
                exp = tag.get("exp", "")
                if not exp:
                    self._error("if/ignore 缺少 exp 属性")
                cond = self._to_bool(self.eval_expression(exp))
                if tagkind == "ignore":
                    cond = not cond
                self._observe_learning_condition(tagstart, cond)
                self.if_executed_stack[-1] = cond
                if not cond:
                    self.exclude_level = self.if_level
            return

        # elsif
        if tagkind == "elsif":
            if self.if_executed_stack:
                if self.if_executed_stack[-1]:
                    self.exclude_level = self.if_level
                elif self.if_level == self.exclude_level:
                    exp = tag.get("exp", "")
                    if not exp:
                        self._error("elsif 缺少 exp 属性")
                    cond = self._to_bool(self.eval_expression(exp))
                    self._observe_learning_condition(tagstart, cond)
                    if cond:
                        self.if_executed_stack[-1] = True
                        self.exclude_level = -1
            return

        # else
        if tagkind == "else":
            if self.if_executed_stack:
                if self.if_executed_stack[-1]:
                    self.exclude_level = self.if_level
                elif self.if_level == self.exclude_level:
                    self.if_executed_stack[-1] = True
                    self.exclude_level = -1
            return

        # endif / endignore
        if tagkind in ("endif", "endignore"):
            if self.exclude_stack:
                self.exclude_level = self.exclude_stack.pop()
            if self.if_executed_stack:
                self.if_executed_stack.pop()
            self.if_level = max(0, self.if_level - 1)
            return

        if not (condition and self.exclude_level == -1):
            return

        # Embedded expressions and macro calls.
        if tagkind == "emb" or (ismacro and tagkind == "other"):
            if ldelim != "":
                self.cur_pos += 1

            if ismacro:
                content = macrocontent
            else:
                exp = tag.get("exp", "")
                if not exp:
                    self._error("emb 缺少 exp 属性")
                content = self._to_str(self.eval_expression(exp)).replace("[", "[[")

            head = self.cur_line_str[:tagstartpos]
            tail = self.cur_line_str[self.cur_pos:]
            buf = head + content + tail
            # A line-mode emb tag needs a continuation marker in the expanded text.
            if ldelim == "" and not self.ignore_cr:
                buf += "\\"
            self.line_buffer = buf
            self.cur_line_str = buf
            self.cur_pos = tagstartpos
            self.line_buffer_using = True

            if ismacro:
                self.push_macro_args(tag)
            # LineBuffer already advanced the parser position.
            self._jumped = True
            return

        # jump
        if tagkind == "jump":
            source = self._position(self.tag_line)
            if self.on_jump(tag):
                self.go_to_storage_and_label(tag.get("storage", ""),
                                             tag.get("target", ""), _track=False)
                self._observe_runtime_transfer(source, "jump", dynamic=dynamic_target)
                self._jumped = True
            return

        # call
        if tagkind == "call":
            source = self._position(self.tag_line)
            if self.on_call(tag):
                self._step_next(ldelim)
                self.push_call_stack()
                self.go_to_storage_and_label(tag.get("storage", ""),
                                             tag.get("target", ""), _track=False)
                self._observe_runtime_transfer(source, "call", dynamic=dynamic_target)
                self._jumped = True
            return

        # return
        if tagkind == "return":
            source = self._position(self.tag_line)
            if self.on_return(tag):
                self.pop_call_stack(tag.get("storage", ""), tag.get("target", ""))
                self._observe_runtime_transfer(source, "return", dynamic=dynamic_target)
                self._jumped = True
            return

        if tagkind == "macro":
            self.recording_name = (tag.get("name") or "").lower()
            if not self.recording_name:
                self._error("macro 缺少 name 属性")
            self.recording_macro = True
            self.recording_str = ""
            return

        # macropop
        if tagkind == "macropop":
            self.pop_macro_args()
            return

        # erasemacro
        if tagkind == "erasemacro":
            name = (tag.get("name") or "").lower()
            if name not in self.macros:
                self._error("erasemacro: 宏不存在 %s" % name)
            del self.macros[name]
            return

    # ==================================================================
    # Parser control methods.
    # ==================================================================

    def _debug(self, msg, level=2):
        """Send debug messages to the parser's log callback."""
        if self.debug_level >= level:
            try:
                print("[KAG] %s : %s" % (self.storage_short, msg))
            except Exception:
                pass

    def clear_call_stack(self):
        self.call_stack.clear()
        self.macro_args.clear()
        self.macro_arg_stack_base = 0
        if self._story is not None:
            try:
                self._story.drop_frames(self)
            except Exception:
                pass

    def clear_buffer(self):
        self.line_buffer = ""
        self.line_buffer_using = False

    def rewind(self):
        self.cur_line = 0
        self.cur_pos = 0
        self.line_buffer_using = False
        self.cur_line_str = self.lines[0] if self.lines else ""

    def break_condition_and_macro(self):
        """Reset conditional and macro expansion state."""
        self.recording_macro = False
        self.recording_str = ""
        self.recording_name = ""
        self.exclude_level = -1
        self.if_level = 0
        self.exclude_stack = []
        self.if_executed_stack = []
        self.line_buffer = ""
        self.line_buffer_using = False
        del self.macro_args[self.macro_arg_stack_base:]

    def interrupt(self):
        self.interrupted = True

    def reset_interrupt(self):
        self.interrupted = False

    def get_call_stack_depth(self):
        return len(self.call_stack)

    # ==================================================================
    # Read-only runtime metadata. Tag execution does not depend on it.
    # ==================================================================

    def get_scenario_index(self):
        """Return a detached, script-visible copy of the static index."""
        index = self._scenario_index
        return {
            "version": index["version"],
            "storage": self.storage_name,
            "labels": [dict(item) for item in index["labels"]],
            "nodes": [dict(item, tags=tuple(item["tags"]))
                      for item in index["nodes"]],
        }

    def get_execution_node(self, line=None):
        """Return the secondary node containing *line* without evaluating it."""
        if line is None:
            line = self.tag_line
        try:
            line = int(line)
        except (TypeError, ValueError):
            return None
        if not self.lines:
            return None
        node_id = self.lines.node_at(line)
        if node_id < 0:
            return None
        node = self._scenario_index["nodes"][node_id]
        return dict(node, tags=tuple(node["tags"]), storage=self.storage_name,
                    version=self._scenario_index["version"])

    def get_execution_nodes(self, label=None):
        """Return nodes for a label, or all nodes when label is omitted."""
        nodes = self._scenario_index["nodes"]
        if label:
            if not self.lines:
                return []
            wanted = str(label).lstrip("*")
            lower = wanted.lower()
            matching = [item["line"] for item in self._scenario_index["labels"]
                        if item["name"].lower() == lower]
            if not matching:
                return []
            start = min(matching)
            label_starts = self.lines.label_starts
            following = bisect_right(label_starts, start)
            end = label_starts[following] if following < len(label_starts) else len(self.lines)
            starts = self._scenario_index["starts"]
            nodes = nodes[bisect_right(starts, start) - 1:bisect_right(starts, end - 1)]
        return [dict(item, tags=tuple(item["tags"])) for item in nodes]

    def get_scenario_cache_stats(self):
        return self.lines.stats() if self.lines else None

    def begin_runtime_generation(self):
        """Discard only observation data and return the new scheduler epoch."""
        self._navigation_source = None
        self._runtime_position = None
        self._runtime_origin = None
        self.runtime_wait_position = None
        if self._story is not None:
            self._story.reset()
        return self._runtime_graph.advance_generation()

    @property
    def runtime_generation(self):
        return self._runtime_graph.generation

    def observe_runtime_tag(self, tag):
        """Record an already executed tag without evaluating or dispatching it."""
        position = self._position(self.tag_line)
        name = tag.get("tagname")
        if self._navigation_source is not None:
            self._observe_runtime_transfer(self._navigation_source, "navigate", self.tag_line)
        if position == self._runtime_position and name in ("ch", "r"):
            return
        if name in ("l", "p", "s"):
            self.runtime_wait_serial += 1
            self.runtime_wait_position = (self.tag_line, self.cur_line, self.cur_pos)
        self._runtime_position = position
        self._runtime_origin = position
        self._runtime_graph.observe(self.storage_name, self.get_execution_node(self.tag_line), tag)
        if self._story is not None:
            self._story.observe(self, position, tag)

    def _position(self, line):
        return self.storage_name, self.lines, line

    def _navigation_position(self):
        return self._navigation_source or self._runtime_origin

    def _observe_learning_condition(self, column, result):
        if self.runtime_learning is not None:
            try:
                self.runtime_learning.record_condition(self, column, result)
            except Exception:
                pass

    def _observe_runtime_transfer(self, source, kind, line=None, *, dynamic=False):
        self.runtime_transfer_serial += 1
        self.runtime_wait_position = None
        self._navigation_source = None
        self._runtime_position = None
        target = self._position(self.cur_line if line is None else line)
        self._runtime_origin = target if source is not None else None
        if self.runtime_learning is not None and source is not None:
            try:
                self.runtime_learning.record_transfer(
                    self, source, target, selected=dynamic or kind == "navigate"
                )
            except Exception:
                pass
        try:
            if self._story is not None:
                kind = self._story.transfer(self, source, target, kind)
            if source is None:
                return
            origin, scene, number = source
            if scene:
                index = scene.node_at(number)
                if index >= 0:
                    source_node = dict(scene.index["nodes"][index], version=scene.index["version"])
                    self._runtime_graph.transfer(
                        origin, source_node, self.storage_name, self.get_execution_node(target[2]), kind)
        except Exception:
            pass

    def call_label(self, label):
        source = self._navigation_position()
        self.push_call_stack()
        if label:
            self.go_to_label(label, _track=False)
        self._observe_runtime_transfer(source, "call")

    def get_runtime_graph(self):
        """Return detached runtime observations, never part of store/restore."""
        graph = self._runtime_graph.snapshot()
        if self._story is not None:
            story = self._story.snapshot()
            graph.update(story)
            graph["labelWindow"] = tuple((storage, label) for storage, _, label in story["forwardWindow"])
        return graph

    def get_macro_args(self):
        return self.macro_args[-1] if self.macro_args else None

    def set_process_special_tags(self, b):
        self.process_special_tags = bool(b)

    def get_process_special_tags(self):
        return self.process_special_tags

    def set_ignore_cr(self, b):
        self.ignore_cr = bool(b)

    def get_ignore_cr(self):
        return self.ignore_cr

    def set_debug_level(self, level):
        self.debug_level = int(level)

    def get_debug_level(self):
        return self.debug_level

    def assign(self, other):
        """Copy parser state from another instance."""
        self.storage_name = other.storage_name
        self.storage_short = other.storage_short
        self._loaded_scenario_generation = other._loaded_scenario_generation
        self.lines = other.lines
        self.label_cache = other.label_cache
        self.label_lines = other.label_lines
        self.label_aliases = other.label_aliases
        self._scenario_index = other._scenario_index
        self._runtime_graph = _RuntimeStoryGraph(
            other._runtime_graph.max_nodes,
            other._runtime_graph.max_edges,
            other._runtime_graph.label_window_limit)
        self._runtime_graph.generation = other._runtime_graph.generation
        for key, value in other._runtime_graph.nodes.items():
            self._runtime_graph.nodes[key] = dict(value)
        for key, target_info in other._runtime_graph.edges.items():
            self._runtime_graph._set_edge(key, target_info)
        self._runtime_graph.label_window.extend(other._runtime_graph.label_window)
        self._runtime_graph.current = other._runtime_graph.current
        self._runtime_position = None
        self._runtime_origin = other._runtime_origin
        self._navigation_source = None
        self.runtime_transfer_serial += 1
        self.runtime_wait_position = None
        if self._story is not None:
            self._story.reset()

        self.cur_line = other.cur_line
        self.cur_pos = other.cur_pos
        self.cur_line_str = other.cur_line_str
        self.line_buffer = other.line_buffer
        self.line_buffer_using = other.line_buffer_using
        self.label = other.label
        self.page = other.page
        self.tag_line = other.tag_line

        if other is not self:
            self.macros.clear()
            self.macros.update(other.macros)
        self.macro_args = [dict(a) for a in other.macro_args]
        self.macro_arg_stack_base = other.macro_arg_stack_base
        self.call_stack = [
            dict(frame, exclude_stack=list(frame["exclude_stack"]),
                 if_executed_stack=list(frame["if_executed_stack"]))
            for frame in other.call_stack
        ]

        self.exclude_level = other.exclude_level
        self.if_level = other.if_level
        self.exclude_stack = list(other.exclude_stack)
        self.if_executed_stack = list(other.if_executed_stack)

        self.recording_macro = other.recording_macro
        self.recording_str = other.recording_str
        self.recording_name = other.recording_name
        self.interrupted = other.interrupted
        self.ignore_cr = other.ignore_cr
        self.process_special_tags = other.process_special_tags
        self.debug_level = other.debug_level
