"""In-game host for a subset of Win32 dialog templates."""

from .interp import TjsRuntimeError, to_int, to_str


CLASSES = {0x80: "BUTTON", 0x81: "EDIT", 0x82: "STATIC", 0x83: "LISTBOX",
           0x84: "SCROLLBAR", 0x85: "COMBOBOX"}
KINDS = {"button", "edit", "static", "listbox", "combobox", "comboboxex32"}
WS_VISIBLE = 0x10000000
WS_DISABLED = 0x08000000
LBS_OWNERDRAWFIXED = 0x10
LBS_OWNERDRAWVARIABLE = 0x20
LBS_HASSTRINGS = 0x40


def class_name(value):
    return CLASSES.get(value, "") if type(value) is int else to_str(value)


class PortableDialog:
    def __init__(self, header, items, handles, notify):
        self.header = dict(header, enabled=True)
        self.items = []
        self.by_id = {0: self.header}
        self.by_handle = {}
        for item in items:
            kind = class_name(item["windowClass"]).casefold()
            style = item["style"]
            if (kind not in KINDS or (kind == "edit" and style & 0x20)
                    or (kind == "static" and (style & 0x1f) in (3, 15))
                    or (kind == "button" and (style & 15) not in (0, 1, 2, 3, 4, 5, 6, 7, 9, 11))
                    or (kind in ("combobox", "comboboxex32") and style & 0x30)):
                raise TjsRuntimeError("WIN32Dialog portable host does not support this control style: " + kind)
            handle = next(handles)
            control = dict(item, kind=kind, handle=handle, enabled=not item["style"] & WS_DISABLED,
                           check=0, entries=[], item_data=[], combo_fields=[], selection=-1, selected=set(), top=0,
                           row_height=20, row_heights=[] if kind == "listbox" and style & LBS_OWNERDRAWVARIABLE else None,
                           scroll_inset=0, scroll_revision=0, bitmap=None,
                           readonly=bool(item["style"] & 0x800) if kind == "edit" else False)
            self.items.append(control)
            self.by_id.setdefault(item["id"], control)
            self.by_handle[handle] = control
        self.notify = notify
        self._result = None
        self.finished = None
        self.modeless = False
        self.window = 0
        self.position = None
        self.changed_window = None
        self.activate = None
        self.paint = None
        self.focus = None
        self.message = ""
        self.buttons = ()
        self.cancel_id = 2
        self.default_id = None
        self.command_result = None
        self.visible = True
        self.tabs = ()
        self.palette = None

    @property
    def result(self):
        return self._result

    @result.setter
    def result(self, value):
        self._result = value
        if value is not None and self.finished is not None:
            callback, self.finished = self.finished, None
            callback()

    def refresh(self):
        if self.changed_window is not None:
            self.changed_window()

    def activate_window(self):
        if self.activate is not None:
            self.activate()

    def move(self, x, y):
        self.position = (int(x), int(y))
        self.header["x"], self.header["y"] = self.position
        self.refresh()

    @property
    def focus_handle(self):
        if self.focus in self.by_handle:
            return self.focus
        return next((c["handle"] for c in self.items if c["kind"] == "edit"
                     and c["enabled"] and not c["readonly"] and c["style"] & WS_VISIBLE), None)

    def default_command(self):
        if self.buttons:
            return self.command(self.default_id)
        controls = [c for c in self.items if c["kind"] == "button" and c["style"] & WS_VISIBLE
                    and c["enabled"] and (c["style"] & 15 == 1 or c["id"] == 1)]
        preferred = next((c for c in controls if c["style"] & 15 == 1), None)
        if preferred or controls:
            return self.click((preferred or controls[0])["handle"])

    def command(self, identifier, code=0, handle=0):
        if self.result is None:
            wp = (identifier & 0xffff) | ((code & 0xffff) << 16)
            self.notify("onCommand", 0x111, wp, handle)
        return self.result

    def cancel(self):
        if self.result is None and self.cancel_id is not None:
            self.notify("onClose", 0x10, 0, 0)
        return self.result

    def set_text(self, control, value, *, user=False):
        kind = control.get("kind")
        if user and (self.result is not None or not control["enabled"] or control["readonly"]):
            return
        previous = control["title"]
        if kind == "edit" and control["style"] & 4:
            value = value.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")
        control["title"] = value
        if kind == "edit" and (not control["style"] & 4 or user) and (not user or previous != value):
            self.command(control["id"], 0x300, control["handle"])
        self.refresh()

    def enable(self, control, enabled):
        control["enabled"] = enabled
        control["style"] = (control["style"] & ~WS_DISABLED) | (0 if enabled else WS_DISABLED)
        self.refresh()

    def set_style(self, control, style):
        control["style"] = style
        control["enabled"] = not style & WS_DISABLED
        if control.get("kind") == "edit":
            control["readonly"] = bool(style & 0x800)
        self.refresh()

    def click(self, handle, index=None):
        control = self.by_handle.get(handle)
        if (self.result is not None or control is None or not control["enabled"]
                or not control["style"] & WS_VISIBLE):
            return self.result
        self.activate_window()
        self.focus = handle
        kind, style = control["kind"], control["style"]
        if kind == "button":
            flavor = style & 15
            if flavor == 7:
                return
            if flavor in (3, 6):
                control["check"] = (control["check"] + 1) % (3 if flavor == 6 else 2)
            elif flavor == 9:
                pos = self.items.index(control)
                start = pos
                while start > 0 and not self.items[start]["style"] & 0x20000:
                    start -= 1
                for entry in self.items[start:]:
                    if entry is not self.items[start] and entry["style"] & 0x20000:
                        break
                    if entry["kind"] == "button" and entry["style"] & 15 in (4, 9):
                        entry["check"] = int(entry is control)
            self.refresh()
            return self.command(control["id"], 0, handle)
        if (kind not in ("listbox", "combobox", "comboboxex32") or index is None
                or not 0 <= index < len(control["entries"])):
            return
        if kind == "listbox" and style & 0x808:
            control["selected"].symmetric_difference_update((index,))
        control["selection"] = index
        if kind != "listbox":
            control["title"] = control["entries"][index]
        self.refresh()
        if kind != "listbox" or style & 1:
            return self.command(control["id"], 1, handle)

    def send(self, control, message, wp, lp):
        kind, style = control["kind"], control["style"]
        if kind == "button":
            if message in (0xf0, 0xf2):
                return control["check"]
            if message == 0xf1:
                control["check"] = wp
                return 0
            if message == 0xf5:
                self.click(control["handle"])
                return 0
        if kind == "edit":
            if message == 0xcf:
                self.set_style(control, (control["style"] & ~0x800) | (0x800 if wp else 0))
                return 1
            if message in (0xb1, 0xb7):
                return 0  # The portable editor manages its own selection and caret.
        if kind not in ("listbox", "combobox", "comboboxex32"):
            raise TjsRuntimeError("WIN32Dialog unsupported portable control message " + hex(message))
        entries = control["entries"]
        listbox = kind == "listbox"
        multi = listbox and bool(style & 0x808)
        if listbox and message in (0x199, 0x19a):  # LB_GETITEMDATA / LB_SETITEMDATA
            if not 0 <= wp < len(entries):
                return -1
            if message == 0x199:
                return control["item_data"][wp]
            control["item_data"][wp] = to_int(lp)
            return 0
        if listbox and message in (0x1a0, 0x1a1):  # LB_SETITEMHEIGHT / LB_GETITEMHEIGHT
            rows = control["row_heights"]
            if rows is not None and not 0 <= wp < len(entries):
                return control["row_height"] if message == 0x1a1 and not entries else -1
            if message == 0x1a1:
                return control["row_height"] if rows is None else rows[wp]
            height = to_int(lp) & 0xffff
            if not height:
                return -1
            if rows is None:
                control["row_height"] = height
            else:
                rows[wp] = height
            return 0
        if message == (0x180 if listbox else 0x143) or listbox and message == 0x181:
            opaque = listbox and style & (LBS_OWNERDRAWFIXED | LBS_OWNERDRAWVARIABLE) and not style & LBS_HASSTRINGS
            value = "" if opaque else to_str(lp)
            if message == 0x181:  # LB_INSERTSTRING bypasses LBS_SORT.
                index = len(entries) if wp == -1 else wp
                if not 0 <= index <= len(entries):
                    return -1
            else:
                sorted_items = not opaque and bool(style & (2 if listbox else 0x100))
                index = next((i for i, text in enumerate(entries) if text.casefold() > value.casefold()),
                             len(entries)) if sorted_items else len(entries)
            entries.insert(index, value)
            control["item_data"].insert(index, to_int(lp) if opaque else 0)
            control["combo_fields"].insert(index, [0] * 5)
            if control["row_heights"] is not None:
                control["row_heights"].insert(index, control["row_height"])
            if control["selection"] >= index:
                control["selection"] += 1
            control["selected"] = {i + (i >= index) for i in control["selected"]}
            return index
        if message == (0x182 if listbox else 0x144):
            if not 0 <= wp < len(entries):
                return -1
            entries.pop(wp)
            control["item_data"].pop(wp)
            control["combo_fields"].pop(wp)
            if control["row_heights"] is not None:
                control["row_heights"].pop(wp)
                if not entries or control["top"] >= len(entries):
                    self.set_list_top(control, max(0, len(entries) - 1))
            current = control["selection"]
            control["selection"] = -1 if current == wp else current - (current > wp)
            control["selected"] = {i - (i > wp) for i in control["selected"] if i != wp}
            if not listbox and current == wp:
                control["title"] = ""
            return len(entries)
        if message == (0x184 if listbox else 0x14b):
            entries.clear()
            control["item_data"].clear()
            control["combo_fields"].clear()
            if control["row_heights"] is not None:
                control["row_heights"].clear()
            control.update(selection=-1, selected=set())
            self.set_list_top(control, 0)
            if not listbox:
                control["title"] = ""
            return 0
        if message == (0x18b if listbox else 0x146):
            return len(entries)
        if message == (0x188 if listbox else 0x147):
            return control["selection"]
        if message == (0x186 if listbox else 0x14e):
            if multi or not -1 <= wp < len(entries):
                return -1
            control["selection"] = wp
            if not listbox:
                control["title"] = entries[wp] if wp >= 0 else ""
            return wp
        if listbox:
            if message == 0x18e:
                return control["top"]
            if message == 0x197:
                if not 0 <= wp < len(entries):
                    return -1
                self.set_list_top(control, wp)
                return 0
            if message == 0x187:
                return int(wp in control["selected"] if multi else wp == control["selection"]) if 0 <= wp < len(entries) else -1
            if message == 0x185 and multi:
                number = to_int(lp)
                if number != -1 and not 0 <= number < len(entries):
                    return -1
                selected = range(len(entries)) if number == -1 else (number,)
                (control["selected"].update if wp else control["selected"].difference_update)(selected)
                return 0
        raise TjsRuntimeError("WIN32Dialog unsupported portable control message " + hex(message))

    @staticmethod
    def set_list_top(control, index):
        control.update(top=index, scroll_inset=0, scroll_revision=control["scroll_revision"] + 1)

    def combo_record(self, control, message, fields, value):
        mask, index, _, length, *values = fields
        entries, metadata = control["entries"], control["combo_fields"]
        if message == 0x40b:
            if index == -1:
                index = len(entries)
            if not 0 <= index <= len(entries):
                return -1, fields, ""
            entries.insert(index, value if mask & 1 else "")
            metadata.insert(index, [0] * 5)
            control["item_data"].insert(index, 0)
            if control["selection"] >= index:
                control["selection"] += 1
        elif not -1 <= index < len(entries):
            return 0, fields, ""
        elif message == 0x40c and mask & 1:
            if index >= 0:
                entries[index] = value
            if index == -1 or control["selection"] == index:
                control["title"] = value
        if message == 0x40d:
            title = control["title"] if index < 0 else entries[index]
            text = (title.split("\0", 1)[0].encode("utf-16-le", "surrogatepass")[:max(0, length - 1) * 2]
                    .decode("utf-16-le", "surrogatepass")) if mask & 1 else ""
            return 1, [*fields[:4], *(metadata[index] if index >= 0 else [0] * 5)], text
        if index >= 0:
            for i, flag in enumerate((2, 4, 8, 16, 32)):
                if mask & flag:
                    metadata[index][i] = values[i]
        self.refresh()
        return index if message == 0x40b else 1, fields, ""


class PortablePropertySheet(PortableDialog):
    APPLY = 0x3021

    def __init__(self, caption, pages, titles, handles, initialize, notify):
        width = max(page.header["cx"] for page in pages)
        super().__init__(dict(title=caption, cx=width, cy=0), (), handles, None)
        self.tabs = tuple(titles)
        self.pages = pages
        self.window = next(handles)
        self.window_ids = [next(handles) for page in pages]
        self.page_ids = [next(handles) for page in pages]
        self.selected = -1
        self.initialize = initialize
        self.notify_page = notify
        self.opened = set()
        self.changed = set()
        self.busy = False
        self.default_id = 1
        self.buttons = (1, 2, self.APPLY)
        self.cancel_to_close = False

    @property
    def current_page(self):
        return self.pages[self.selected]

    def _select(self, index):
        if not 0 <= index < len(self.pages) or self.result is not None:
            return False
        if index == self.selected:
            return True
        if self.selected >= 0 and self.notify_page(self.selected, -201, 0):  # PSN_KILLACTIVE
            return False
        if self.result is not None:
            return False
        if index not in self.opened:
            self.opened.add(index)
            self.initialize(index)
        if self.result is not None:
            return False
        if self.notify_page(index, -200, 0) or self.result is not None:  # PSN_SETACTIVE
            return False
        self.selected = index
        return True

    def select(self, index):
        if self.busy:
            return False
        self.busy = True
        try:
            return self._select(index)
        finally:
            self.busy = False

    def select_tab(self, index):
        self.activate_window()
        self.select(index)
        return self.result

    def cancel(self):
        return self.command(2)

    def command(self, identifier, code=0, handle=0):
        if self.busy or self.result is not None:
            return self.result
        self.busy = True
        try:
            if identifier == 2 and not self.cancel_to_close:
                if self.selected >= 0 and self.notify_page(self.selected, -209, 0):  # PSN_QUERYCANCEL
                    return
                for index in sorted(self.opened):
                    self.notify_page(index, -203, 0)  # PSN_RESET
                self.result = 0
            elif identifier == 1 or identifier == self.APPLY and self.changed:
                if self.selected >= 0 and self.notify_page(self.selected, -201, 0):
                    return
                for index in sorted(self.opened):
                    result = self.notify_page(index, -202, int(identifier == 1))  # PSN_APPLY
                    if result:
                        if result == 1 and index != self.selected:
                            self._select(index)
                        return
                self.changed.clear()
                if identifier == 1:
                    self.result = 1
        finally:
            self.busy = False
        return self.result

    def message_for(self, index, name, wp, lp):
        def lookup(values, key):
            return values.index(key) if key in values else -1

        def window_at(i):
            return self.window_ids[i] if i in self.opened else 0

        if name == "SETCURSEL":
            return int(self.select(lookup(self.page_ids, to_int(lp)) if lp else wp))
        if name in ("CHANGED", "UNCHANGED"):
            page = lookup(self.window_ids, wp) if wp else index
            if page in self.opened:
                (self.changed.add if name == "CHANGED" else self.changed.discard)(page)
            return 0
        if name == "GETCURRENTPAGEHWND":
            return window_at(self.selected)
        if name == "HWNDTOINDEX":
            return lookup(self.window_ids, wp) if wp else index
        if name == "INDEXTOHWND":
            return window_at(wp)
        if name == "PAGETOINDEX":
            return lookup(self.page_ids, to_int(lp))
        if name == "INDEXTOPAGE":
            return self.page_ids[wp] if 0 <= wp < len(self.page_ids) else 0
        if name == "SETTITLE":
            self.header["title"] = to_str(lp)
            return 0
        if name == "GETRESULT":
            return self.result or 0
        if name == "PRESSBUTTON":
            if wp in (3, 4, 5):
                self.command({3: 1, 4: self.APPLY, 5: 2}[wp])
            return 0
        if name == "CANCELTOCLOSE":
            self.cancel_to_close = True
            return 0
        raise TjsRuntimeError("WIN32Dialog unsupported portable property sheet message " + name)


class PortableColorDialog(PortableDialog):
    STANDARD_COLORS = (0x000000, 0x808080, 0xc0c0c0, 0xffffff, 0x800000, 0xff0000, 0x808000, 0xffff00,
                       0x008000, 0x00ff00, 0x008080, 0x00ffff, 0x000080, 0x0000ff, 0x800080, 0xff00ff)

    def __init__(self, caption, initial, palette, flags, handles):
        super().__init__(dict(title=caption, cx=172, cy=0), (), handles, None)
        self.palette = [color & 0xffffff for color in palette]
        self.hex_value = format(initial & 0xffffff, "06X")
        self.custom_allowed = not flags & 4
        self.custom_open = bool(flags & 2) and self.custom_allowed
        self.palette_index = 0
        self.buttons = (1, 2)
        self.default_id = 1

    @property
    def rgb(self):
        return int(self.hex_value, 16) if len(self.hex_value) == 6 and all(
            char in "0123456789ABCDEFabcdef" for char in self.hex_value) else None

    def select_color(self, color, index=None):
        self.hex_value = format(color & 0xffffff, "06X")
        if index is not None:
            self.palette_index = index

    def open_custom(self):
        self.custom_open = self.custom_allowed

    def add_color(self):
        rgb = self.rgb
        if self.custom_open and rgb is not None:
            self.palette[self.palette_index] = rgb
            self.palette_index = (self.palette_index + 1) % len(self.palette)

    def command(self, identifier, code=0, handle=0):
        if self.result is None and (identifier == 2 or identifier == 1 and self.rgb is not None):
            self.result = identifier
        return self.result

    def cancel(self):
        return self.command(2)
