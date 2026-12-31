"""Win32 dialog templates and ownership of native dialog windows."""

import struct

from .interp import TjsRuntimeError


def _identifier(value):
    if type(value) is int:
        return struct.pack("<HH", 0xffff, value & 0xffff) if value else b"\0\0"
    return (str(value).partition("\0")[0] + "\0").encode("utf-16-le", "surrogatepass")


def _geometry(spec):
    values = tuple(spec[key] for key in ("x", "y", "cx", "cy"))
    if not all(-32768 <= value <= 32767 for value in values):
        raise TjsRuntimeError("WIN32Dialog template coordinate out of range")
    return values


def dialog_template(header, items):
    """Write a DLGTEMPLATEEX, including UTF-16 titles and DWORD item alignment."""
    if len(items) > 65535:
        raise TjsRuntimeError("WIN32Dialog template has too many items")
    out = bytearray(struct.pack("<HHIIIHhhhh", 1, 0xffff, header["helpID"] & 0xffffffff,
                                header["exStyle"] & 0xffffffff, header["style"] & 0xffffffff,
                                len(items), *_geometry(header)))
    for key in ("menu", "windowClass", "title"):
        out.extend(_identifier(header[key]))
    if header["style"] & 0x40:  # DS_SETFONT
        out.extend(struct.pack("<HHBB", header["pointSize"] & 0xffff, header["weight"] & 0xffff,
                               header["italic"] & 0xff, header["charset"] & 0xff))
        out.extend(_identifier(header["typeFace"] or "MS Shell Dlg"))
    for item in items:
        out.extend(b"\0" * (-len(out) % 4))
        out.extend(struct.pack("<IIIhhhhI", item["helpID"] & 0xffffffff, item["exStyle"] & 0xffffffff,
                               item["style"] & 0xffffffff, *_geometry(item), item["id"] & 0xffffffff))
        for key in ("windowClass", "title"):
            out.extend(_identifier(item[key]))
        out.extend(b"\0\0")
    return bytes(out)


def common_controls(flags):
    import ctypes as C
    from ctypes import wintypes as W
    from .window_host import _bind

    value = (W.DWORD * 2)(8, flags & 0xffffffff)
    return int(bool(_bind(C.windll.comctl32, "InitCommonControlsEx", W.BOOL, C.c_void_p)(value)))


def message_box(owner, text, caption, flags):
    import ctypes as C
    from ctypes import wintypes as W
    from .window_host import _bind

    show = _bind(C.windll.user32, "MessageBoxW", C.c_int, W.HWND, W.LPCWSTR, W.LPCWSTR, W.UINT)
    return show(owner, text, caption, flags & 0xffffffff)


def choose_color(owner, rgb, palette, flags):
    import ctypes as C
    from ctypes import wintypes as W
    from .window_host import _bind

    class ChooseColor(C.Structure):
        _fields_ = [("size", W.DWORD), ("owner", W.HWND), ("instance", W.HWND),
                    ("result", W.DWORD), ("colors", C.POINTER(W.DWORD)),
                    ("flags", W.DWORD), ("param", W.LPARAM), ("hook", C.c_void_p),
                    ("template", W.LPCWSTR)]

    def swap(value):
        return ((value & 255) << 16) | (value & 0xff00) | ((value >> 16) & 255)

    colors = (W.DWORD * 16)(*(swap(color) for color in palette))
    spec = ChooseColor(C.sizeof(ChooseColor), owner, None, swap(rgb), colors, flags | 1)
    choose = _bind(C.windll.comdlg32, "ChooseColorW", W.BOOL, C.POINTER(ChooseColor))
    return (swap(spec.result), [swap(color) for color in colors]) if choose(C.byref(spec)) else None


def pump_windows_messages():
    import ctypes as C
    from ctypes import wintypes as W
    from .window_host import _bind

    user = C.windll.user32
    msg = W.MSG()
    peek = _bind(user, "PeekMessageW", W.BOOL, C.POINTER(W.MSG), W.HWND, W.UINT, W.UINT, W.UINT)
    dispatch = _bind(user, "DispatchMessageW", C.c_ssize_t, C.POINTER(W.MSG))
    translate = _bind(user, "TranslateMessage", W.BOOL, C.POINTER(W.MSG))
    for _ in range(64):
        if not peek(C.byref(msg), None, 0, 0, 1):
            break
        if msg.message == 0x12:  # WM_QUIT
            _bind(user, "PostQuitMessage", None, C.c_int)(msg.wParam)
            break
        translate(C.byref(msg))
        dispatch(C.byref(msg))


def property_sheet(pages, owner, caption, start, modeless):
    import ctypes as C
    from ctypes import wintypes as W
    from .window_host import _bind

    class Page(C.Structure):
        _fields_ = [("size", W.DWORD), ("flags", W.DWORD), ("module", W.HINSTANCE),
                    ("template", C.c_void_p), ("icon", W.HANDLE), ("title", W.LPCWSTR),
                    ("procedure", C.c_void_p), ("param", W.LPARAM), ("callback", C.c_void_p),
                    ("ref_parent", C.c_void_p), ("header_title", W.LPCWSTR), ("header_subtitle", W.LPCWSTR),
                    ("activation_context", W.HANDLE), ("header_bitmap", W.HBITMAP)]

    class Sheet(C.Structure):
        _fields_ = [("size", W.DWORD), ("flags", W.DWORD), ("parent", W.HWND), ("module", W.HINSTANCE),
                    ("icon", W.HANDLE), ("caption", W.LPCWSTR), ("count", W.UINT),
                    ("start", C.c_size_t), ("pages", C.POINTER(Page)), ("callback", C.c_void_p),
                    ("watermark", W.HBITMAP), ("palette", W.HPALETTE), ("header", W.HBITMAP)]

    module = _bind(C.windll.kernel32, "GetModuleHandleW", W.HMODULE, W.LPCWSTR)(None)
    templates = []
    native = (Page * len(pages))()
    for index, (dialog, template, title) in enumerate(pages):
        buf = C.create_string_buffer(template)
        templates.append(buf)
        native[index] = Page(C.sizeof(Page), 1 | (8 if title else 0), module,
                             C.cast(buf, C.c_void_p), None, title,
                             C.cast(dialog._proc, C.c_void_p))
    head = Sheet(C.sizeof(Sheet), 8 | (0x400 if modeless else 0), owner, module,
                 None, caption, len(pages), start, native)
    show = _bind(C.windll.comctl32, "PropertySheetW", C.c_ssize_t, C.POINTER(Sheet))
    result = show(C.byref(head))
    if result == -1:
        raise TjsRuntimeError("WIN32Dialog could not create the property sheet")
    return result, (head, native, templates)


def load_dialog_resource(path, resource):
    """Read a dialog resource without loading executable code from the DLL."""
    import ctypes as C
    from ctypes import wintypes as W
    from .window_host import _bind

    kernel = C.windll.kernel32
    load = _bind(kernel, "LoadLibraryExW", W.HMODULE, W.LPCWSTR, W.HANDLE, W.DWORD)
    module = load(path, None, 0x2 | 0x20) if path else _bind(
        kernel, "GetModuleHandleW", W.HMODULE, W.LPCWSTR)(None)
    if not module:
        raise TjsRuntimeError("WIN32Dialog could not load the dialog resource module")
    try:
        name = C.c_void_p(resource & 0xffff) if type(resource) is int else C.cast(C.c_wchar_p(resource), C.c_void_p)
        handle = _bind(kernel, "FindResourceW", W.HANDLE, W.HMODULE, C.c_void_p, C.c_void_p)(module, name, 5)
        if handle:
            resource_data = _bind(kernel, "LoadResource", W.HANDLE, W.HMODULE, W.HANDLE)(module, handle)
            length = _bind(kernel, "SizeofResource", W.DWORD, W.HMODULE, W.HANDLE)(module, handle)
            address = _bind(kernel, "LockResource", C.c_void_p, W.HANDLE)(resource_data)
            if length and address:
                return C.string_at(address, length)
        raise TjsRuntimeError("WIN32Dialog resource was not found")
    finally:
        if path:
            _bind(kernel, "FreeLibrary", W.BOOL, W.HMODULE)(module)


class WindowsDialog:
    def __init__(self, modeless, event, destroyed, report_error):
        import ctypes as C
        from ctypes import wintypes as W
        from .window_host import _bind

        self.C, self.W = C, W
        self.api = C.WinDLL("user32", use_last_error=True)
        self.bind = _bind
        self.modeless = modeless
        self.handle = 0
        self._error = None
        self._closing = False
        self._callbacks = True
        self._opening = True
        self._bitmaps = {}
        self._icon = 0
        self._message_hook = 0
        self._hook_proc = None
        self.property_page = False
        proc_type = C.WINFUNCTYPE(C.c_ssize_t, W.HWND, W.UINT, W.WPARAM, W.LPARAM)
        self._proc_type = proc_type

        @proc_type
        def receive(hwnd, msg, wp, lp):
            if msg == 0x0082:  # WM_NCDESTROY
                if self._message_hook:
                    self.fn("UnhookWindowsHookEx", W.BOOL, W.HHOOK)(self._message_hook)
                    self._message_hook = 0
                self.handle = 0
                if self._icon:
                    self.fn("DestroyIcon", W.BOOL, W.HANDLE)(self._icon)
                    self._icon = 0
                for bitmap in self._bitmaps.values():
                    self.delete_bitmap(bitmap)
                self._bitmaps.clear()
                destroyed()
                return 0
            if msg == 0x0110:  # WM_INITDIALOG
                self.handle = hwnd
            if self.handle and self._callbacks and not self._closing:
                try:
                    result = event(msg, wp, lp)
                    if result is not None:
                        return int(result)
                except Exception as error:
                    if self._opening:
                        self._error = error
                    elif self.modeless:
                        report_error(error)
                    self.close(-1, quiet=True)
            return 0

        self._proc = receive

    def fn(self, name, result, *arguments):
        return self.bind(self.api, name, result, *arguments)

    def route_modeless_keys(self):
        C, W = self.C, self.W
        callback = C.WINFUNCTYPE(C.c_ssize_t, C.c_int, W.WPARAM, W.LPARAM)
        forward = self.fn("CallNextHookEx", C.c_ssize_t, W.HHOOK, C.c_int, W.WPARAM, W.LPARAM)
        is_child = self.fn("IsChild", W.BOOL, W.HWND, W.HWND)
        is_dialog_message = self.fn("IsDialogMessageW", W.BOOL, W.HWND, C.POINTER(W.MSG))

        @callback
        def route(code, wparam, lparam):
            if code >= 0 and wparam == 1 and self.handle:
                msg = C.cast(lparam, C.POINTER(W.MSG))
                info = msg.contents
                if 0x100 <= info.message <= 0x109 and (
                        info.hwnd == self.handle or is_child(self.handle, info.hwnd)):
                    if is_dialog_message(self.handle, msg):
                        info.message = 0
                        info.wParam = 0
                        info.lParam = 0
            return forward(None, code, wparam, lparam)

        thread = self.bind(C.windll.kernel32, "GetCurrentThreadId", W.DWORD)()
        self._hook_proc = route
        self._message_hook = self.fn("SetWindowsHookExW", W.HHOOK, C.c_int,
                                     callback, W.HINSTANCE, W.DWORD)(3, route, None, thread)

    def open(self, template, owner, *, activate=None):
        C, W = self.C, self.W
        data = C.create_string_buffer(template)
        module = self.bind(C.windll.kernel32, "GetModuleHandleW", W.HMODULE, W.LPCWSTR)(None)
        name = "CreateDialogIndirectParamW" if self.modeless else "DialogBoxIndirectParamW"
        create = self.fn(name, W.HWND if self.modeless else C.c_ssize_t,
                         W.HINSTANCE, C.c_void_p, W.HWND, self._proc_type, W.LPARAM)
        C.set_last_error(0)
        result = create(module, data, owner or None, self._proc, 0)
        if self._error is not None:
            raise self._error
        if self.modeless:
            if self.handle:
                self.route_modeless_keys()
                if activate is not None:
                    self.show(5 if activate else 8)
            elif not result and not self._closing:
                raise TjsRuntimeError("WIN32Dialog could not create the modeless window (Win32 error %d)"
                                      % C.get_last_error())
            if self._error is not None:
                raise self._error
            self._opening = False
            return self.handle or 0
        if result == -1 and not self._closing:
            raise TjsRuntimeError("WIN32Dialog could not create the modal window (Win32 error %d)"
                                  % C.get_last_error())
        return result

    def close(self, result, *, quiet=False):
        if not self.handle or self._closing:
            return
        self._callbacks = self._callbacks and not quiet
        self._closing = True
        W = self.W
        if self.property_page:
            C, W = self.C, self.W
            parent = self.fn("GetParent", W.HWND, W.HWND)(self.handle)
            if parent:
                # Press the sheet's Cancel button. The sheet owns all page windows.
                self.send(parent, 0x471, 5, 0)  # PSM_PRESSBUTTON, PSBTN_CANCEL
                if (self.sheet_modeless and self.fn("IsWindow", W.BOOL, W.HWND)(parent)
                        and not self.send(parent, 0x476, 0, 0)):  # PSM_GETCURRENTPAGEHWND
                    self.fn("DestroyWindow", W.BOOL, W.HWND)(parent)
            if self.handle:
                self._closing = False  # The sheet can veto Cancel.
        elif self.modeless:
            self.fn("DestroyWindow", W.BOOL, W.HWND)(self.handle)
        else:
            self.fn("EndDialog", W.BOOL, W.HWND, self.C.c_ssize_t)(self.handle, result)

    def show(self, command):
        if self.handle:
            self.fn("ShowWindow", self.W.BOOL, self.W.HWND, self.C.c_int)(self.handle, command)

    def bring_to_front(self):
        if self.handle:
            self.fn("BringWindowToTop", self.W.BOOL, self.W.HWND)(self.handle)

    def activate(self):
        W = self.W
        if self.handle:
            self.fn("SetWindowPos", W.BOOL, W.HWND, W.HWND, *([self.C.c_int] * 4), W.UINT)(
                self.handle, W.HWND(-2), 0, 0, 0, 0, 0x43)

    def parent(self):
        return self.fn("GetParent", self.W.HWND, self.W.HWND)(self.handle) or 0 if self.handle else 0

    def set_message_result(self, value):
        C, W = self.C, self.W
        name = "SetWindowLongPtrW" if C.sizeof(C.c_void_p) == 8 else "SetWindowLongW"
        self.fn(name, C.c_ssize_t, W.HWND, C.c_int, C.c_ssize_t)(self.handle, 0, value)

    def set_icon(self, kind, data):
        C, W = self.C, self.W
        handle, owned = 0, False
        if kind == "default":
            handle = self.fn("LoadIconW", W.HANDLE, W.HINSTANCE, C.c_void_p)(None, 32512)
        elif kind == "ico":
            handle = self.fn("CreateIconFromResourceEx", W.HANDLE, C.c_char_p, W.DWORD, W.BOOL,
                             W.DWORD, C.c_int, C.c_int, W.UINT)(data, len(data), True, 0x30000, 16, 16, 0)
            owned = bool(handle)
        elif kind == "rgba":
            from .window_host import rgba_window_bitmap

            class IconInfo(C.Structure):
                _fields_ = [("icon", W.BOOL), ("x", W.DWORD), ("y", W.DWORD),
                            ("mask", W.HBITMAP), ("color", W.HBITMAP)]

            with rgba_window_bitmap(data, (128, 128), premultiply=False) as (color, width, height):
                mask_data = bytes(((width + 15) // 16) * 2 * height)
                mask = self.bind(C.windll.gdi32, "CreateBitmap", W.HBITMAP, C.c_int, C.c_int,
                                 W.UINT, W.UINT, C.c_char_p)(width, height, 1, 1, mask_data)
                if mask:
                    try:
                        spec = IconInfo(True, 0, 0, mask, color)
                        handle = self.fn("CreateIconIndirect", W.HANDLE, C.POINTER(IconInfo))(C.byref(spec))
                        owned = bool(handle)
                    finally:
                        self.delete_bitmap(mask)
        if not handle and kind is not None:
            return False
        self.send(self.handle, 0x80, 0, handle)  # WM_SETICON, ICON_SMALL
        previous = self._icon
        self._icon = handle if owned else 0
        if previous:
            self.fn("DestroyIcon", W.BOOL, W.HANDLE)(previous)
        return True

    def redraw(self, item):
        C, W = self.C, self.W
        self.fn("RedrawWindow", W.BOOL, W.HWND, C.c_void_p, W.HRGN, W.UINT)(item, None, None, 0x185)

    def item(self, identifier):
        if not self.handle:
            return 0
        if not identifier:
            return self.handle
        return self.fn("GetDlgItem", self.W.HWND, self.W.HWND, self.C.c_int)(self.handle, identifier) or 0

    def text(self, item):
        C, W = self.C, self.W
        length = self.fn("GetWindowTextLengthW", C.c_int, W.HWND)(item)
        buf = C.create_unicode_buffer(length + 1)
        self.fn("GetWindowTextW", C.c_int, W.HWND, W.LPWSTR, C.c_int)(item, buf, len(buf))
        return buf.value

    def classname(self, item):
        C, W = self.C, self.W
        buf = C.create_unicode_buffer(256)
        self.fn("GetClassNameW", C.c_int, W.HWND, W.LPWSTR, C.c_int)(item, buf, len(buf))
        return buf.value

    def send(self, item, message, wp, lp):
        C, W = self.C, self.W
        text = C.c_wchar_p(lp) if isinstance(lp, str) else None
        value = C.cast(text, C.c_void_p).value if text is not None else lp
        return self.fn("SendMessageW", C.c_ssize_t, W.HWND, W.UINT, W.WPARAM, W.LPARAM)(
            item, message, wp, value)

    def notification(self, address):
        C, W = self.C, self.W

        class NMHDR(C.Structure):
            _fields_ = [("hwndFrom", W.HWND), ("idFrom", C.c_size_t), ("code", C.c_int)]

        if address:
            header = NMHDR.from_address(address)
            values = dict(hwndFrom=header.hwndFrom or 0, idFrom=header.idFrom & 0xffffffff,
                          code=header.code & 0xffffffff)
            raw = bytes(header)
            if not header.hwndFrom:
                return values, raw
            control = self.classname(header.hwndFrom).casefold()
            if control == "syslistview32" and header.code in (-100, -101, -102, -103, -104, -108, -109, -111, -121):
                class ListViewNotification(C.Structure):
                    _fields_ = [("header", NMHDR), ("item", C.c_int), ("sub_item", C.c_int),
                                ("new_state", W.UINT), ("old_state", W.UINT), ("changed", W.UINT),
                                ("action", W.POINT), ("data", W.LPARAM)]

                raw = bytes(ListViewNotification.from_address(address))
            elif control == "comboboxex32" and header.code in (-805, -806):
                char = C.c_wchar if header.code == -806 else C.c_char

                class ComboEndEdit(C.Structure):
                    _fields_ = [("header", NMHDR), ("changed", W.BOOL), ("selection", C.c_int),
                                ("text", char * 260), ("reason", C.c_int)]

                # Include fields through iWhy. Avoid copying alignment padding after the last field.
                raw = C.string_at(address, ComboEndEdit.reason.offset + C.sizeof(C.c_int))
            return values, raw

    def item_id(self, handle):
        C, W = self.C, self.W
        if not self.handle or not handle:
            return 0
        if self.fn("GetParent", W.HWND, W.HWND)(handle) != self.handle:
            return 0
        return self.fn("GetDlgCtrlID", C.c_int, W.HWND)(handle)

    def map_rect(self, coordinates):
        C, W = self.C, self.W
        rect = W.RECT(*coordinates)
        if self.fn("MapDialogRect", W.BOOL, W.HWND, C.POINTER(W.RECT))(self.handle, C.byref(rect)):
            return rect.left, rect.top, rect.right, rect.bottom

    def invalidate_rect(self, coordinates, erase):
        C, W = self.C, self.W
        rect = W.RECT(*coordinates) if coordinates is not None else None
        return self.fn("InvalidateRect", W.BOOL, W.HWND, C.POINTER(W.RECT), W.BOOL)(
            self.handle, C.byref(rect) if rect is not None else None, erase)

    def scroll_info(self, handle, bar, changes=None):
        C, W = self.C, self.W

        class ScrollInfo(C.Structure):
            _fields_ = [("size", W.UINT), ("mask", W.UINT), ("min", C.c_int),
                        ("max", C.c_int), ("page", W.UINT), ("pos", C.c_int),
                        ("trackpos", C.c_int)]

        spec = ScrollInfo(C.sizeof(ScrollInfo))
        if changes is None:
            spec.mask = 0x17
            if self.fn("GetScrollInfo", W.BOOL, W.HWND, C.c_int, C.POINTER(ScrollInfo))(
                    handle, bar, C.byref(spec)):
                return {name: getattr(spec, name) for name in ("min", "max", "page", "pos", "trackpos")}
            return None
        for name, flag in (("min", 1), ("max", 1), ("page", 2), ("pos", 4)):
            if name in changes:
                setattr(spec, name, changes[name])
                spec.mask |= flag
        if spec.mask & 1 and ("min" not in changes or "max" not in changes):
            previous = self.scroll_info(handle, bar) or {}
            for name in ("min", "max"):
                if name not in changes:
                    setattr(spec, name, previous.get(name, 0))
        return self.fn("SetScrollInfo", C.c_int, W.HWND, C.c_int, C.POINTER(ScrollInfo), W.BOOL)(
            handle, bar, C.byref(spec), True)

    def tab_item(self, handle, message, index, value):
        return self.tab_record(handle, message, index, 1, 0, 0, value, 0, 0, 0)[0]

    def tab_record(self, handle, message, index, mask, state, state_mask, value, length, image, param):
        C, W = self.C, self.W

        class TabItem(C.Structure):
            _fields_ = [("mask", W.UINT), ("state", W.DWORD), ("state_mask", W.DWORD),
                        ("text", W.LPWSTR), ("length", C.c_int), ("image", C.c_int), ("data", W.LPARAM)]

        reading = message == 0x133c
        text = C.create_unicode_buffer(length) if reading and mask & 1 else C.create_unicode_buffer(value)
        spec = TabItem(mask, state, state_mask, C.cast(text, W.LPWSTR), len(text), image, param)
        result = self.send(handle, message, index, C.addressof(spec))
        return result, spec.state, text.value, spec.image, spec.data

    def listview_record(self, handle, message, index, column, fields, value, reading):
        C, W = self.C, self.W

        class Column(C.Structure):
            _fields_ = [("mask", W.UINT), ("fmt", C.c_int), ("width", C.c_int),
                        ("text", C.c_void_p), ("length", C.c_int), ("sub_item", C.c_int),
                        ("image", C.c_int), ("order", C.c_int), ("min_width", C.c_int),
                        ("default_width", C.c_int), ("ideal_width", C.c_int)]

        class Item(C.Structure):
            _fields_ = [("mask", W.UINT), ("item", C.c_int), ("sub_item", C.c_int),
                        ("state", W.UINT), ("state_mask", W.UINT), ("text", C.c_void_p),
                        ("length", C.c_int), ("image", C.c_int), ("data", W.LPARAM),
                        ("indent", C.c_int), ("group_id", C.c_int), ("columns", W.UINT),
                        ("column_ids", C.c_void_p), ("column_formats", C.c_void_p), ("group", C.c_int)]

        # Include native trailing fields even when the TJS descriptor ends earlier.
        kind, pointer_at, length_at, flag = (Column, 3, 4, 4) if column else (Item, 5, 6, 1)
        text = None
        if fields[0] & flag:
            text = C.create_unicode_buffer(fields[length_at]) if reading else C.create_unicode_buffer(value)
        fields = list(fields)
        fields[pointer_at] = C.addressof(text) if text is not None else 0
        fields[length_at] = len(text) if text is not None else 0
        spec = kind(*fields)
        result = self.send(handle, message, index, C.addressof(spec))
        output = [getattr(spec, name) or 0 for name, _ in kind._fields_[:len(fields)]]
        return result, output, text.value if reading and text is not None else ""

    def show_tab_page(self, tab, child):
        C, W = self.C, self.W
        if child.parent() != self.handle:
            self.fn("SetParent", W.HWND, W.HWND, W.HWND)(child.handle, self.handle)
        rect = W.RECT()
        self.fn("GetClientRect", W.BOOL, W.HWND, C.POINTER(W.RECT))(tab, C.byref(rect))
        self.send(tab, 0x1328, 0, C.addressof(rect))  # TCM_ADJUSTRECT
        self.fn("MapWindowPoints", C.c_int, W.HWND, W.HWND, C.c_void_p, W.UINT)(
            tab, self.handle, C.byref(rect), 2)
        self.fn("MoveWindow", W.BOOL, W.HWND, *([C.c_int] * 4), W.BOOL)(
            child.handle, rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top, False)
        child.show(5)

    def draw_item(self, address):
        C, W = self.C, self.W

        class DrawItem(C.Structure):
            _fields_ = [(key, W.UINT) for key in ("ctrlType", "ctrlID", "itemID", "itemAction", "itemState")]
            _fields_ += [("hwndItem", W.HWND), ("dc", W.HDC), ("rect", W.RECT), ("itemData", C.c_size_t)]

        if address:
            item = DrawItem.from_address(address)
            bounds = item.rect
            return item.dc, dict(
                **{key: getattr(item, key) for key in ("ctrlType", "ctrlID", "itemID", "itemAction",
                                                       "itemState", "itemData")},
                hwndItem=item.hwndItem or 0,
                itemRect=(bounds.left, bounds.top, bounds.right - bounds.left, bounds.bottom - bounds.top))

    def draw_rgba(self, dc, image, x, y):
        C, W = self.C, self.W
        width, height = image.width, image.height
        data = bytearray(image.rgba)
        data[0::4], data[2::4] = data[2::4], data[0::4]
        header = struct.pack("<IiiHHIIiiII", 40, width, -height, 1, 32, 0, len(data), 0, 0, 0, 0)
        stretch = self.bind(C.windll.gdi32, "StretchDIBits", C.c_int, W.HDC,
                            *([C.c_int] * 8), C.c_char_p, C.c_char_p, W.UINT, W.DWORD)
        return stretch(dc, x, y, width, height, 0, 0, width, height, bytes(data), header, 0, 0xcc0020)

    def control_colors(self, dc, foreground, background):
        C, W = self.C, self.W
        for name, value in (("SetTextColor", foreground), ("SetBkColor", background)):
            if value is not None:
                rgb = ((value & 255) << 16) | (value & 0xff00) | ((value >> 16) & 255)
                self.bind(C.windll.gdi32, name, W.DWORD, W.HDC, W.DWORD)(dc, rgb)

    def combo_record(self, handle, message, fields, value):
        C, W = self.C, self.W

        class ComboBoxItem(C.Structure):
            _fields_ = [("mask", W.UINT), ("index", C.c_ssize_t), ("text", C.c_void_p), ("length", C.c_int),
                        ("image", C.c_int), ("selected", C.c_int), ("overlay", C.c_int),
                        ("indent", C.c_int), ("param", W.LPARAM)]

        mask, index, _, length, image, selected, overlay, indent, param = fields
        reading = message == 0x40d
        text = C.create_unicode_buffer(length if reading else value) if mask & 1 else None
        entry = ComboBoxItem(mask, index, C.addressof(text) if text is not None else None,
                             length if reading and text is not None else len(text) if text is not None else 0,
                             image, selected, overlay, indent, param)
        result = self.send(handle, message, 0, C.addressof(entry))
        title = ""
        if reading and result and entry.text and entry.text != C.c_void_p(-1).value:
            title = text.value if entry.text == C.addressof(text) else C.wstring_at(entry.text)
            title = title.encode("utf-16-le", "surrogatepass")[:(length - 1) * 2].decode("utf-16-le", "surrogatepass")
        return result, (entry.mask, entry.index, 0, entry.length, entry.image,
                        entry.selected, entry.overlay, entry.indent, entry.param), title

    def delete_bitmap(self, bitmap):
        self.bind(self.C.windll.gdi32, "DeleteObject", self.W.BOOL, self.W.HANDLE)(bitmap)

    def set_item_bitmap(self, item, image):
        C, W = self.C, self.W
        kind = self.classname(item).casefold()
        message = {"static": 0x172, "button": 0xf7}.get(kind)  # STM_SETIMAGE, BM_SETIMAGE
        if message is None:
            raise TjsRuntimeError("WIN32Dialog bitmap controls must be Static or Button")
        handle = 0
        if image is not None:
            width, height = image.width, image.height
            header = struct.pack("<IiiHHIIiiII", 40, width, -height, 1, 32, 0,
                                 width * height * 4, 0, 0, 0, 0)
            bits = C.c_void_p()
            create = self.bind(C.windll.gdi32, "CreateDIBSection", W.HBITMAP, W.HDC, C.c_char_p,
                               W.UINT, C.POINTER(C.c_void_p), W.HANDLE, W.DWORD)
            handle = create(None, header, 0, C.byref(bits), None, 0)
            if not handle:
                raise TjsRuntimeError("WIN32Dialog could not allocate a control bitmap")
            bgra = bytearray(image.rgba)
            bgra[0::4], bgra[2::4] = bgra[2::4], bgra[0::4]
            C.memmove(bits, bytes(bgra), len(bgra))
        old = self._bitmaps.pop(item, None)
        if handle:
            self._bitmaps[item] = handle
        self.send(item, message, 0, handle)  # IMAGE_BITMAP
        if old:
            self.delete_bitmap(old)

    def bounds(self, item, client=False):
        from .window_host import window_rect
        rect = window_rect(item, client)
        if item and item != self.handle and rect is not None and not client:
            x, y, w, h = rect
            point = self.W.POINT(x, y)
            self.fn("ScreenToClient", self.W.BOOL, self.W.HWND, self.C.POINTER(self.W.POINT))(
                self.handle, self.C.byref(point))
            rect = (point.x, point.y, w, h)
        return rect or (0, 0, 0, 0)
