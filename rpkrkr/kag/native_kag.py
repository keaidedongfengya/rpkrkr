# -*- coding: utf-8 -*-
"""Expose the Python KAG parser as the native TJS KAGParser class."""

from ..tjs.interp import (
    NULL, NativeClass, NativeFunction, TjsArray, TjsObject, TjsRuntimeError,
    to_bool, to_int, to_str,
)
from ..tjs.legacy_windows import legacy_integer, legacy_string

__all__ = ["install_kagparser_class", "history_lines"]

#: Optional tag hook invoked before TJS handlers for tracing or compatibility adjustments.
TAG_HOOK = {"fn": None}


def history_lines(interp, layer):
    """Read HistoryLayer's completed records and the line still being written."""
    if not isinstance(layer, TjsObject) or layer.invalid:
        return ()
    lines = []
    if to_bool(layer.get("everypage")):
        get_page = layer.get("getPage")
        if hasattr(get_page, "call"):
            complete = min(to_int(layer.get("dataPages")), to_int(layer.get("maxPages")) - 1)
            for index in range(max(0, complete) + 1):
                page = get_page.call(interp, layer, [index])
                if isinstance(page, TjsArray):
                    end = to_int(layer.get("dataPos")) if index >= complete else len(page.items)
                    lines.extend(page.items[:end])
    else:
        get_line = layer.get("getLine")
        if hasattr(get_line, "call"):
            count = min(to_int(layer.get("dataLines")), to_int(layer.get("maxLines")))
            lines.extend(get_line.call(interp, layer, [index]) for index in range(count - 1))
    lines.append(layer.get("currentLine"))
    return tuple(line for line in lines if isinstance(line, str) and line.strip())


def _fn(name, cb):
    return NativeFunction(name, cb)


def _arg(args, i, default=None):
    return args[i] if i < len(args) else default


def _to_tjs(value):
    """Convert Python containers to TJS objects and arrays."""
    if isinstance(value, dict):
        obj = TjsObject()
        for k, v in value.items():
            obj.set(k, _to_tjs(v))
        return obj
    if isinstance(value, (list, tuple)):
        return TjsArray([_to_tjs(v) for v in value])
    return value


def _from_tjs(value):
    """Convert TJS containers to Python dictionaries and lists."""
    if isinstance(value, TjsArray):
        return [_from_tjs(v) for v in value.items]
    if isinstance(value, TjsObject):
        return {k: _from_tjs(value.get(k)) for k in value.keys()}
    return value


def _dictionary_view(mapping):
    view = TjsObject()
    view.props = mapping
    return view


def install_kagparser_class(interp, loader, evaluator, *, scenario_blocks=True,
                            scenario_temporary=True, story_window=True):
    from .parser import KAGParser, KAGSyntaxError

    cls = NativeClass("KAGParser")

    def _sync_position(this, p):
        this.set("curLine", p.cur_line)
        this.set("curPos", p.cur_pos)
        this.set("curLabel", p.label)
        this.set("storageName", p.storage_name)

    def _script_label(label):
        return "*" + label if label and not label.startswith("*") else label

    def _required(args):
        if not args:
            raise TjsRuntimeError(interp.messages.get("TJSBadParamCount", "Bad parameter count"))
        return args[0]

    def ctor(this, args):
        parser = KAGParser(loader=loader, evaluator=evaluator, scenario_blocks=scenario_blocks,
                           scenario_temporary=scenario_temporary, story_window=story_window)
        parser.set_debug_level(1)
        this.set("_parser", parser)
        this.set("_cur_tag", None)
        this.set("_macros", _dictionary_view(parser.macros))

        # Forward parser callbacks such as onLabel to the owning TJS object.
        # KAG uses them to update the state included in bookmarks.
        def _fire(name, cbargs):
            fn = this.get(name)
            if not hasattr(fn, "call"):
                return True
            try:
                return fn.call(interp, this, cbargs)
            except Exception as e:
                try:
                    be = this.get("_backend")
                    if be is not None:
                        be.log("KAGParser %s EXC %r" % (name, e))
                except Exception:
                    pass
                return True

        def _on_label(label, page):
            _sync_position(this, parser)
            _fire("onLabel", [_script_label(label), page])

        def _on_jump(tag):
            return to_bool(_fire("onJump", [_to_tjs(tag)]))

        def _on_call(tag):
            return to_bool(_fire("onCall", [_to_tjs(tag)]))

        def _on_return(tag):
            return to_bool(_fire("onReturn", [_to_tjs(tag)]))

        def _on_after_return():
            _sync_position(this, parser)
            _fire("onAfterReturn", [])

        def _on_script(script, storage, line):
            handler = interp.get_member(this, "onScript")
            if hasattr(handler, "call"):
                _sync_position(this, parser)
                handler.call(interp, this, [script, storage, line])

        def _scenario_event(event, storage):
            handler = interp.get_member(this, event)
            if hasattr(handler, "call"):
                return handler.call(interp, this, [storage])

        def _on_scenario_loaded(storage):
            _sync_position(this, parser)
            _scenario_event("onScenarioLoaded", storage)

        parser.on_label = _on_label
        parser.on_jump = _on_jump
        parser.on_call = _on_call
        parser.on_return = _on_return
        parser.on_after_return = _on_after_return
        parser.on_script = _on_script
        parser.on_scenario_load = lambda storage: _scenario_event("onScenarioLoad", storage)
        parser.on_scenario_loaded = _on_scenario_loaded
        return None

    cls.methods["KAGParser"] = _fn("KAGParser", ctor)
    cls.methods["finalize"] = _fn("finalize", lambda this, args: None)

    def _p(this):
        return this.get("_parser")

    def _assign(this, args):
        source = _arg(args, 0)
        other = _p(source) if isinstance(source, TjsObject) and not source.invalid else None
        if not isinstance(other, KAGParser):
            raise TjsRuntimeError("KAGParser.assign requires a KAGParser")
        if source is not this:
            parser = _p(this)
            parser.assign(other)
            _sync_position(this, parser)
            this.set("_cur_tag", None)

    def _get_next_tag(this, args):
        p = _p(this)
        if p is None:
            return None
        tag = p.get_next_tag()
        # Expose the current parser position to TJS.
        _sync_position(this, p)
        if tag is None:
            return None
        try:
            _h = TAG_HOOK.get("fn")
            if _h is not None and not p.storage_name.lower().endswith(".asd"):
                _h(tag)
        except Exception:
            pass
        obj = _to_tjs(tag)
        this.set("_cur_tag", obj)
        return obj

    def _goto_label(this, args):
        label = legacy_string(_required(args))
        if label:
            p = _p(this)
            try:
                p.go_to_label(label)
            except KAGSyntaxError as error:
                raise TjsRuntimeError(str(error)) from None
            _sync_position(this, p)

    def _goto_storage_and_label(this, args):
        p = _p(this)
        if p is not None:
            p.go_to_storage_and_label(to_str(_arg(args, 0, "")),
                                      to_str(_arg(args, 1, "")))
        return None

    def _call_label(this, args):
        if not args:
            raise TjsRuntimeError("KAGParser.callLabel requires a label")
        p = _p(this)
        if p is not None:
            p.call_label(to_str(args[0]))
            _sync_position(this, p)

    def _load_scenario(this, args):
        name = legacy_string(_required(args))
        try:
            _p(this).load_scenario(name)
        except KAGSyntaxError as error:
            raise TjsRuntimeError(str(error)) from None

    def _interrupt(this, args):
        p = _p(this)
        if p is not None:
            p.interrupt()
        return None

    def _reset_interrupt(this, args):
        p = _p(this)
        if p is not None:
            p.reset_interrupt()
        return None

    def _clear_call_stack(this, args):
        p = _p(this)
        if p is not None:
            p.clear_call_stack()

    def _clear(this, args):
        p = _p(this)
        if p is not None:
            p.clear()
            this.set("_cur_tag", None)
            this.set("_macro_views", None)
            _sync_position(this, p)

    def _store(this, args):
        p = _p(this)
        return _to_tjs(p.store_state()) if p is not None else None

    def _restore(this, args):
        p = _p(this)
        if p is not None:
            p.restore_state(_from_tjs(_arg(args, 0)))
            _sync_position(this, p)
        return None

    def _get_label(this, args):
        p = _p(this)
        return p.label if p is not None else ""

    def _get_line(this, args):
        p = _p(this)
        return p.cur_line if p is not None else 0

    def _get_pos(this, args):
        p = _p(this)
        return p.cur_pos if p is not None else 0

    def _get_line_str(this, args):
        p = _p(this)
        if p is None:
            return ""
        if p.cur_line == 0 and p.cur_pos == 0 and not p.cur_line_str and p.lines:
            return p.lines[0]
        return p.cur_line_str

    def _get_storage(this, args):
        p = _p(this)
        return p.storage_name if p is not None else ""

    def _get_call_depth(this, args):
        p = _p(this)
        return p.get_call_stack_depth() if p is not None else 0

    def _get_macro_top(this, args):
        p = _p(this)
        if p is None or not p.macro_args:
            this.set("_macro_views", None)
            return None
        views = this.get("_macro_views") or {}
        active = {}
        for frame in p.macro_args:
            key = id(frame)
            active[key] = views.get(key) or _dictionary_view(frame)
        this.set("_macro_views", active)
        return active[id(p.macro_args[-1])]

    def _get_macro_params(this, args):
        frame = _get_macro_top(this, args)
        return frame if frame is not None else NULL

    def _pop_macro_args(this, args):
        try:
            _p(this).pop_macro_args()
        except KAGSyntaxError as error:
            raise TjsRuntimeError(str(error)) from None
        _get_macro_top(this, ())

    def _get_scenario_index(this, args):
        p = _p(this)
        return _to_tjs(p.get_scenario_index()) if p is not None else None

    def _get_scenario_cache_stats(this, args):
        p = _p(this)
        return _to_tjs(p.get_scenario_cache_stats()) if p is not None else None

    def _get_execution_node(this, args):
        p = _p(this)
        if p is None:
            return None
        line = _arg(args, 0, None)
        node = p.get_execution_node(None if line is None else to_int(line))
        return _to_tjs(node) if node is not None else None

    def _get_execution_nodes(this, args):
        p = _p(this)
        if p is None:
            return _to_tjs([])
        label = _arg(args, 0, None)
        label = None if label is None else to_str(label)
        return _to_tjs(p.get_execution_nodes(label))

    def _begin_runtime_generation(this, args):
        p = _p(this)
        return p.begin_runtime_generation() if p is not None else 0

    def _get_runtime_graph(this, args):
        p = _p(this)
        return _to_tjs(p.get_runtime_graph()) if p is not None else None

    def _set_special(this, args):
        p = _p(this)
        if p is not None:
            p.set_process_special_tags(to_bool(_arg(args, 0, True)))
        return None

    def _get_special(this, args):
        p = _p(this)
        return p.get_process_special_tags() if p is not None else True

    def _set_ignore_cr(this, args):
        p = _p(this)
        if p is not None:
            p.set_ignore_cr(to_bool(_arg(args, 0, False)))
        return None

    def _get_ignore_cr(this, args):
        p = _p(this)
        return p.get_ignore_cr() if p is not None else False

    def _set_debug(this, args):
        p = _p(this)
        if p is not None:
            p.set_debug_level(legacy_integer(_arg(args, 0, 0)))
        return None

    def _get_debug(this, args):
        p = _p(this)
        return p.get_debug_level() if p is not None else 0

    cls.methods.update({
        "getNextTag": _fn("getNextTag", _get_next_tag),
        "gotoLabel": _fn("gotoLabel", _goto_label),
        "goToLabel": _fn("goToLabel", _goto_label),
        "gotoStorageAndLabel": _fn("gotoStorageAndLabel", _goto_storage_and_label),
        "goToStorageAndLabel": _fn("goToStorageAndLabel", _goto_storage_and_label),
        "callLabel": _fn("callLabel", _call_label),
        "loadScenario": _fn("loadScenario", _load_scenario),
        "interrupt": _fn("interrupt", _interrupt),
        "resetInterrupt": _fn("resetInterrupt", _reset_interrupt),
        "clear": _fn("clear", _clear),
        "clearCallStack": _fn("clearCallStack", _clear_call_stack),
        "popMacroArgs": _fn("popMacroArgs", _pop_macro_args),
        "assign": _fn("assign", _assign),
        "store": _fn("store", _store),
        "restore": _fn("restore", _restore),
        "getCurLabel": _fn("getCurLabel", _get_label),
        "getCurLine": _fn("getCurLine", _get_line),
        "getCurPos": _fn("getCurPos", _get_pos),
        "getStorageName": _fn("getStorageName", _get_storage),
        "getCallStackDepth": _fn("getCallStackDepth", _get_call_depth),
        "getMacroTop": _fn("getMacroTop", _get_macro_top),
        "getScenarioIndex": _fn("getScenarioIndex", _get_scenario_index),
        "getScenarioCacheStats": _fn("getScenarioCacheStats", _get_scenario_cache_stats),
        "getExecutionNode": _fn("getExecutionNode", _get_execution_node),
        "getExecutionNodes": _fn("getExecutionNodes", _get_execution_nodes),
        "beginRuntimeGeneration": _fn("beginRuntimeGeneration", _begin_runtime_generation),
        "getRuntimeGraph": _fn("getRuntimeGraph", _get_runtime_graph),
        "setProcessSpecialTags": _fn("setProcessSpecialTags", _set_special),
        "getProcessSpecialTags": _fn("getProcessSpecialTags", _get_special),
        "setIgnoreCR": _fn("setIgnoreCR", _set_ignore_cr),
        "getIgnoreCR": _fn("getIgnoreCR", _get_ignore_cr),
        "setDebugLevel": _fn("setDebugLevel", _set_debug),
        "getDebugLevel": _fn("getDebugLevel", _get_debug),
    })

    # KAG assigns ignoreCR as a property. Forward writes to the parser
    # so physical line breaks follow the script's setting.
    cls.properties["ignoreCR"] = (
        _fn("(getter)", _get_ignore_cr),
        _fn("(setter)", _set_ignore_cr),
    )
    cls.properties["processSpecialTags"] = (
        _fn("(getter)", _get_special),
        _fn("(setter)", _set_special),
    )
    def _get_public_label(this, args):
        return _script_label(_get_label(this, args))

    cls.properties["curLine"] = (_fn("getCurLine", _get_line), None)
    cls.properties["curPos"] = (_fn("getCurPos", _get_pos), None)
    cls.properties["curLineStr"] = (_fn("getCurLineStr", _get_line_str), None)
    cls.properties["curLabel"] = (_fn("getCurLabel", _get_public_label), None)
    cls.properties["curStorage"] = (_fn("getCurStorage", _get_storage), _fn("setCurStorage", _load_scenario))
    cls.properties["debugLevel"] = (_fn("getDebugLevel", _get_debug), _fn("setDebugLevel", _set_debug))
    cls.properties["callStackDepth"] = (_fn("getCallStackDepth", _get_call_depth), None)

    cls.properties["macros"] = (_fn("getMacros", lambda this, args: this.get("_macros")), None)
    cls.properties["macroParams"] = cls.properties["mp"] = (_fn("getMacroParams", _get_macro_params), None)

    interp.set_global("KAGParser", cls)
    return cls
