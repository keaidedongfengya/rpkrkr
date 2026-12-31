"""KiriKiri Window.menu and MenuItem state shared by the game and the UI."""

from dataclasses import dataclass
from itertools import count
from weakref import WeakValueDictionary, finalize

from .interp import NULL, NativeClass, NativeFunction, TjsArray, TjsClass, TjsError, TjsObject, TjsRuntimeError
from .interp import to_bool, to_str
from .legacy_windows import legacy_integer, legacy_string


_KEY_NAMES = {
    **{chr(key).casefold(): (key, chr(key)) for key in (*range(48, 58), *range(65, 91))},
    **{f"f{i}": (111 + i, f"F{i}") for i in range(1, 25)},
    **{name.casefold(): (key, name) for key, name in (
        (8, "Backspace"), (9, "Tab"), (13, "Enter"), (27, "Esc"), (32, "Space"),
        (33, "PgUp"), (34, "PgDn"), (35, "End"), (36, "Home"), (37, "Left"),
        (38, "Up"), (39, "Right"), (40, "Down"), (45, "Ins"), (46, "Del"),
        (186, ";"), (187, "="), (188, ","), (189, "-"), (190, "."), (191, "/"),
        (192, "`"), (219, "["), (220, "\\"), (221, "]"), (222, "'"),
    )},
}
_KEY_NAMES.update({"escape": _KEY_NAMES["esc"], "insert": _KEY_NAMES["ins"], "delete": _KEY_NAMES["del"],
                   "pageup": _KEY_NAMES["pgup"], "pagedown": _KEY_NAMES["pgdn"], "bksp": _KEY_NAMES["backspace"]})
_MODIFIERS = ((1, "Shift"), (4, "Ctrl"), (2, "Alt"))


def parse_menu_shortcut(text):
    parts = text.split("+")
    modifiers = 0
    choices = {name.casefold(): bit for bit, name in _MODIFIERS}
    for part in parts[:-1]:
        flag = choices.get(part.casefold())
        if flag is None:
            return 0, 0, ""
        modifiers |= flag
    key, label = _KEY_NAMES.get(parts[-1].casefold(), (0, ""))
    return (key, modifiers, "+".join([*(name for bit, name in _MODIFIERS if modifiers & bit), label])) if key else (0, 0, "")


@dataclass(frozen=True)
class MenuEntry:
    command: int
    caption: str
    enabled: bool
    checked: bool
    radio: bool
    children: tuple
    flags: int = 0
    bitmaps: tuple = (None, None, None)


@dataclass(frozen=True)
class MenuPopup:
    command: int
    flags: int
    x: int
    y: int
    entries: tuple
    exclude: tuple | None = None


def _get_arg(args, index, default=None):
    return args[index] if index < len(args) else default


def _ancestors(item):
    while item is not None:
        yield item
        item = item.get("_menu_parent")


def _can_click(item):
    return all(not node.invalid and node.get("_menu_enabled") for node in _ancestors(item))


def _detach(item):
    parent = item.get("_menu_parent")
    if parent is not None:
        _children(parent).remove(item)
        parent.get("_menu_registered").remove(item)
        parent.set("_menu_children_dirty", True)
        item.set("_menu_parent", None)
    return parent


def _children(item):
    return item.get("_menu_children")


def _set_checked(item, checked):
    item.set("_menu_checked", checked)
    parent = item.get("_menu_parent")
    if checked and parent is not None and to_bool(item.get("radio")):
        for sibling in _children(parent):
            if sibling is not item and sibling.get("radio") and sibling.get("group") == item.get("group"):
                sibling.set("_menu_checked", False)


def make_menu_item_class(interp, backend):
    cls = NativeClass("MenuItem")
    commands = count(1)
    storage = getattr(backend, "storage", None)
    # The host for these optional operations is shared by all menu items in the VM.
    popup_menu = getattr(storage, "popup_menu", lambda request: 0)
    menu_handle = getattr(storage, "menu_handle", lambda item, entries: 0)
    refresh_menu = getattr(storage, "refresh_menu", lambda item, entries: None)
    release_menu = getattr(storage, "release_menu", None)
    items_by_command = WeakValueDictionary()

    def changed(item):
        for node in _ancestors(item):
            if node.get("_menu_has_handle"):
                refresh_menu(node.get("_menu_command"), _snapshots(interp, node))

    def dispose(item):
        parent = _detach(item)
        if parent is not None and not getattr(parent, "_invalidating", False):
            changed(parent)
        for child in tuple(_children(item)):
            interp.invalidate(child)
        item.get("_menu_children_view").items.clear()
        item.delete("_menu_window")
        item.delete("_menu_action_owner")
        release = item.get("_menu_handle_finalizer")
        if release is not None:
            release()

    def ctor(item, args):
        owner = _get_arg(args, 0, NULL)
        if not isinstance(owner, (TjsClass, TjsObject)) and not hasattr(owner, "call"):
            raise TjsRuntimeError("MenuItem expects an action owner object")
        second = _get_arg(args, 1)
        window = None
        if isinstance(second, (TjsClass, TjsObject)) or hasattr(second, "call"):
            if second is NULL or not interp.binop("T_INSTANCEOF", second, "Window"):
                raise TjsRuntimeError("MenuItem expects a Window")
            window = second
            second = None
        item.set("caption", legacy_string(second))
        item.set("_menu_action_owner", owner)
        item.set("_menu_window", window)
        item.set("_menu_enabled", 1)
        item.set("_menu_checked", 0)
        item.set("visible", 1)
        item.set("radio", 0)
        item.set("group", 0)
        item.set("shortcut", "")
        item.set("_menu_shortcut", (0, 0))
        item.set("_menu_children", [])
        item.set("_menu_registered", [])
        item.set("_menu_children_view", TjsArray())
        command = next(commands)
        item.set("_menu_command", command)
        item.set("_menu_extensions", {})
        item.set("_menu_refresh", changed)
        items_by_command[command] = item
        item._native_invalidate = dispose

    def insert(parent, args, *, append=False):
        if len(args) < (1 if append else 2):
            raise TjsRuntimeError("MenuItem.add requires an item" if append else "MenuItem.insert requires an item and index")
        child = _get_arg(args, 0)
        if (not isinstance(child, TjsObject) or child.invalid
                or not interp.binop("T_INSTANCEOF", child, cls) or child.get("_menu_window") is not None):
            raise TjsRuntimeError("Expected a MenuItem")
        if child.get("_menu_parent") is not None:
            raise TjsRuntimeError("Menu inserted twice")
        if any(node is child for node in _ancestors(parent)):
            raise TjsRuntimeError("A menu cannot contain itself")
        items = _children(parent)
        index = len(items) if append else legacy_integer(args[1])
        if not 0 <= index <= len(items):
            raise TjsRuntimeError("Menu insertion index out of range")
        items.insert(index, child)
        parent.get("_menu_registered").append(child)
        parent.set("_menu_children_dirty", True)
        child.set("_menu_parent", parent)
        if child.get("_menu_checked"):
            _set_checked(child, True)
        changed(parent)

    def remove(parent, args):
        child = _get_arg(args, 0)
        if not isinstance(child, TjsObject) or child.get("_menu_parent") is not parent:
            raise TjsRuntimeError("The menu item is not a child of this menu")
        _detach(child)
        changed(parent)

    def on_click(item, args):
        owner = item.get("_menu_action_owner")
        if owner is not NULL and isinstance(owner, (TjsClass, TjsObject)) and not getattr(owner, "invalid", False):
            action = interp.get_member(owner, "action")
            if hasattr(action, "call"):
                event = TjsObject()
                event.set("type", "onClick")
                event.set("target", item)
                event.set("source", item)
                action.call(interp, owner, [event])

    def fire_click(item, args):
        def deliver():
            window = root(item, []).get("_menu_window")
            if window is not None and not window.invalid and _can_click(item):
                callback = interp.get_member(item, "onClick")
                if hasattr(callback, "call"):
                    try:
                        callback.call(interp, item, [])
                    except TjsError as error:
                        backend.log("MenuItem.onClick: %r" % (error,))

        backend.trigger(deliver)

    def root(item, args):
        while item.get("_menu_parent") is not None:
            item = item.get("_menu_parent")
        return item

    def index(item, args):
        parent = item.get("_menu_parent")
        return _children(parent).index(item) if parent is not None else -1

    def set_index(item, args):
        parent = item.get("_menu_parent")
        position = legacy_integer(args[0])
        if parent is not None:
            items = _children(parent)
            items.remove(item)
            items.insert(max(0, min(position, len(items))), item)
            changed(parent)

    def get_children(item, args):
        result = item.get("_menu_children_view")
        if item.get("_menu_children_dirty"):
            result.items[:] = item.get("_menu_registered")
            item.set("_menu_children_dirty", False)
        return result

    def popup(item, args):
        if len(args) < 3:
            raise TjsRuntimeError("MenuItem.popup requires flags, x and y")
        flags, x, y = map(legacy_integer, args[:3])
        flags &= 0xffffffff
        owner = root(item, [])
        window = owner.get("_menu_window")
        if item is owner or window is None or window.invalid or not to_bool(interp.get_member(item, "visible")):
            return 0
        entries = _snapshots(interp, item)
        if not entries:
            return 0
        exclude = None
        if len(args) > 3 and isinstance(args[3], TjsObject) and args[3] is not NULL:
            rect = args[3]
            left, top, width, height = (legacy_integer(interp.get_member(rect, name)) for name in ("x", "y", "w", "h"))
            exclude = (left, top, left + width, top + height)
        command = popup_menu(MenuPopup(item.get("_menu_command"), flags, x, y, entries, exclude))
        selected = items_by_command.get(command)
        if (selected is None or selected.invalid or not _can_click(selected)
                or not to_bool(interp.get_member(selected, "visible"))
                or not any(parent is item for parent in _ancestors(selected))):
            return 0
        if flags & 0x100:  # TPM_RETURNCMD
            return command
        if not flags & 0x80:  # TPM_NONOTIFY
            fire_click(selected, [])
        return 1

    def get_handle(item, args):
        command = item.get("_menu_command")
        handle = menu_handle(command, _snapshots(interp, item))
        if handle and not item.get("_menu_has_handle"):
            item.set("_menu_has_handle", True)
            if release_menu is not None:
                item.set("_menu_handle_finalizer", finalize(item, release_menu, command))
        return handle

    def set_value(item, args, name, convert):
        item.set(name, convert(args[0]))
        changed(item)

    def set_shortcut(item, args):
        key, modifiers, label = parse_menu_shortcut(legacy_string(args[0]))
        item.set("shortcut", label)
        item.set("_menu_shortcut", (key, modifiers))
        changed(item)

    def set_checked(item, args):
        _set_checked(item, _flag(args[0]))
        changed(item)

    cls.methods.update({
        "MenuItem": NativeFunction("MenuItem", ctor),
        "finalize": NativeFunction("finalize", lambda t, a: None),
        "add": NativeFunction("add", lambda t, a: insert(t, a, append=True)),
        "insert": NativeFunction("insert", insert),
        "remove": NativeFunction("remove", remove),
        "popup": NativeFunction("popup", popup),
        "onClick": NativeFunction("onClick", on_click),
        "fireClick": NativeFunction("fireClick", fire_click),
    })
    cls.properties.update({
        "checked": (NativeFunction("getChecked", lambda t, a: t.get("_menu_checked")),
                    NativeFunction("setChecked", set_checked)),
        "index": (NativeFunction("getIndex", index), NativeFunction("setIndex", set_index)),
        "children": (NativeFunction("getChildren", get_children), None),
        "parent": (NativeFunction("getParent", lambda t, a: t.get("_menu_parent") or NULL), None),
        "root": (NativeFunction("getRoot", root), None),
        "window": (NativeFunction("getWindow", lambda t, a: t.get("_menu_window") or NULL), None),
        "HMENU": (NativeFunction("getHMENU", get_handle), None),
        "shortcut": (NativeFunction("getShortcut", lambda t, a: t.get("shortcut")),
                     NativeFunction("setShortcut", set_shortcut)),
    })
    for name, slot, convert in (("caption", "caption", legacy_string), ("enabled", "_menu_enabled", _flag),
                                ("visible", "visible", _flag), ("radio", "radio", _flag),
                                ("group", "group", lambda v: legacy_integer(v) & 0xff)):
        cls.properties[name] = (
            NativeFunction("(getter)", lambda t, a, s=slot: t.get(s)),
            NativeFunction("(setter)", lambda t, a, s=slot, c=convert: set_value(t, a, s, c)),
        )
    return cls


def _visible_children(interp, item):
    return [child for child in _children(item)
            if not child.invalid and to_bool(interp.get_member(child, "visible"))]


def _flag(value):
    return int(isinstance(value, bytes) or to_bool(value))


def _snapshots(interp, item):
    entries = []
    for child in _visible_children(interp, item):
        caption = to_str(interp.get_member(child, "caption"))
        shortcut = child.get("shortcut")
        if shortcut and caption != "-" and "\t" not in caption:
            caption += "\t" + shortcut
        extension = child.get("_menu_extensions") or {}
        flags = (0x4000 if extension.get("rightJustify") else 0) | extension.get("break", 0)
        entries.append(MenuEntry(child.get("_menu_command"), caption, _can_click(child),
                                 bool(child.get("_menu_checked")), bool(child.get("radio")),
                                 _snapshots(interp, child), flags,
                                 tuple(extension.get(key) for key in ("bmpItem", "bmpChecked", "bmpUnchecked"))))
    return tuple(entries)


def _open_menu(interp, window, path):
    if window is None or window.invalid or not to_bool(interp.get_member(window, "visible")):
        return None
    root = interp.get_member(window, "menu")
    if root is None or root.invalid or not to_bool(interp.get_member(root, "visible")):
        return None
    item = root
    for key in path:
        item = next((child for child in _visible_children(interp, item) if id(child) == key), None)
        if item is None or not _can_click(item):
            return None
    return item


def window_menu_entries(interp, window, path=()):
    item = _open_menu(interp, window, path)
    if item is None:
        return ()
    return tuple(
        (id(child), to_str(interp.get_member(child, "caption")), _can_click(child),
         to_bool(interp.get_member(child, "checked")), bool(_children(child)))
        for child in _visible_children(interp, item)
    )


def activate_window_menu(interp, window, path):
    item = _open_menu(interp, window, path)
    if path and item is not None and not _children(item) and item.get("caption") != "-":
        fire = interp.get_member(item, "fireClick")
        fire.call(interp, item, [])


def activate_menu_shortcut(interp, window, key, shift):
    root = _open_menu(interp, window, ())
    if root is None:
        return False
    pending = list(reversed(_visible_children(interp, root)))
    while pending:
        item = pending.pop()
        if not _can_click(item):
            continue
        children = _visible_children(interp, item)
        if children:
            pending.extend(reversed(children))
        elif item.get("_menu_shortcut") == (key, shift & 7):
            fire = interp.get_member(item, "fireClick")
            fire.call(interp, item, [])
            return True
    return False
