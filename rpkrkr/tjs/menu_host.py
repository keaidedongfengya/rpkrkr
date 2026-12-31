"""Win32 menu handles and synchronous popup selection for the TJS host."""

from contextlib import ExitStack

class WindowsMenus:
    def __init__(self):
        import ctypes as c
        from ctypes import wintypes as w

        self._c = c
        self._w = w
        self._menus = {}
        self._bitmaps = {}
        self._user = user = c.WinDLL("user32", use_last_error=True)

        class MenuInfo(c.Structure):
            _fields_ = (
                ("size", w.UINT), ("mask", w.UINT), ("type", w.UINT), ("state", w.UINT),
                ("id", w.UINT), ("submenu", w.HMENU), ("checked", w.HBITMAP), ("unchecked", w.HBITMAP),
                ("data", c.c_size_t), ("caption", w.LPWSTR), ("length", w.UINT), ("bitmap", w.HBITMAP),
            )

        self._info = MenuInfo
        user.CreatePopupMenu.argtypes = ()
        user.CreatePopupMenu.restype = w.HMENU
        user.DestroyMenu.argtypes = (w.HMENU,)
        user.DestroyMenu.restype = w.BOOL
        user.GetMenuItemCount.argtypes = (w.HMENU,)
        user.GetMenuItemCount.restype = c.c_int
        user.DeleteMenu.argtypes = (w.HMENU, w.UINT, w.UINT)
        user.DeleteMenu.restype = w.BOOL
        user.InsertMenuItemW.argtypes = (w.HMENU, w.UINT, w.BOOL, c.POINTER(MenuInfo))
        user.InsertMenuItemW.restype = w.BOOL
        user.ClientToScreen.argtypes = (w.HWND, c.POINTER(w.POINT))
        user.ClientToScreen.restype = w.BOOL
        user.TrackPopupMenuEx.argtypes = (w.HMENU, w.UINT, c.c_int, c.c_int, w.HWND, c.c_void_p)
        user.TrackPopupMenuEx.restype = w.UINT

    def _fill(self, handle, entries, resources):
        c, user = self._c, self._user
        from .window_host import rgba_window_bitmap

        def bitmap(value):
            if isinstance(value, int):
                return value or None
            return resources.enter_context(rgba_window_bitmap(value))[0] if value is not None else None

        for position in range(user.GetMenuItemCount(handle) - 1, -1, -1):
            user.DeleteMenu(handle, position, 0x400)  # MF_BYPOSITION
        for position, entry in enumerate(entries):
            item = self._info()
            item.size = c.sizeof(item)
            item.mask = 0x100 | 0x2 | 0x1  # MIIM_FTYPE, MIIM_ID, MIIM_STATE
            item.id = entry.command
            item.state = (0 if entry.enabled else 3) | (8 if entry.checked else 0)
            if entry.caption == "-":
                item.type = 0x800  # MFT_SEPARATOR
            else:
                item.type = entry.flags | (0x200 if entry.radio else 0)  # MFT_RADIOCHECK
                item.mask |= 0x40  # MIIM_STRING
                item.caption = entry.caption
                if entry.children:
                    item.mask |= 0x4  # MIIM_SUBMENU
                    item.submenu = user.CreatePopupMenu()
                    if item.submenu:
                        self._fill(item.submenu, entry.children, resources)
                image, checked, unchecked = map(bitmap, entry.bitmaps)
                if image:
                    item.mask |= 0x80  # MIIM_BITMAP
                    item.bitmap = image
                if checked or unchecked:
                    item.mask |= 0x8   # MIIM_CHECKMARKS
                    item.checked, item.unchecked = checked, unchecked
            if not user.InsertMenuItemW(handle, position, True, c.byref(item)) and item.submenu:
                user.DestroyMenu(item.submenu)

    def handle(self, command, entries):
        handle = self._menus.get(command)
        if not handle:
            handle = self._user.CreatePopupMenu()
            if not handle:
                return 0
            self._menus[command] = handle
        self.refresh(command, entries)
        return handle

    def refresh(self, command, entries):
        handle = self._menus.get(command)
        if handle:
            resources = ExitStack()
            previous = self._bitmaps.get(command)
            self._bitmaps[command] = resources
            try:
                self._fill(handle, entries, resources)
            finally:
                if previous is not None:
                    previous.close()

    def release(self, command):
        handle = self._menus.pop(command, None)
        if handle:
            self._user.DestroyMenu(handle)
        resources = self._bitmaps.pop(command, None)
        if resources is not None:
            resources.close()

    def choose(self, owner, options):
        user = self._user
        point = self._w.POINT(options.x, options.y)
        if not user.ClientToScreen(owner, self._c.byref(point)):
            return 0
        handle = user.CreatePopupMenu()
        if not handle:
            return 0
        resources = ExitStack()
        try:
            self._fill(handle, options.entries, resources)
            parameters = None
            if options.exclude is not None:
                class PopupParameters(self._c.Structure):
                    _fields_ = [("size", self._w.UINT), ("exclude", self._w.RECT)]

                x, y = point.x - options.x, point.y - options.y
                l, t, r, b = options.exclude
                parameters = PopupParameters(self._c.sizeof(PopupParameters), self._w.RECT(l+x, t+y, r+x, b+y))
            # Ask for the command ID. The VM handles notification and return-value rules.
            return user.TrackPopupMenuEx(handle, options.flags | 0x100 | 0x80, point.x, point.y, owner,
                                         self._c.byref(parameters) if parameters is not None else None)
        finally:
            user.DestroyMenu(handle)
            resources.close()
