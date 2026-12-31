"""Native window operations for the Ren'Py desktop host."""

import os
import re
import struct
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile

from ..utils.png import decode_png

try:
    import ctypes as C
except ImportError:
    C = None

def _bind(library, name, result, *arguments):
    function = getattr(library, name)
    function.restype = result
    function.argtypes = arguments
    return function


def display_monitors(sdl, windows=False):
    """Yield device name, primary flag, display bounds and usable bounds."""
    if C is None:
        return []
    if windows:
        from ctypes import wintypes as W

        class MonitorInfo(C.Structure):
            _fields_ = [("size", W.DWORD), ("monitor", W.RECT), ("work", W.RECT),
                        ("flags", W.DWORD), ("device", W.WCHAR * 32)]

        enum_func = C.WINFUNCTYPE(W.BOOL, W.HANDLE, W.HDC, C.POINTER(W.RECT), W.LPARAM)
        user = C.windll.user32
        read = _bind(user, "GetMonitorInfoW", W.BOOL, W.HANDLE, C.POINTER(MonitorInfo))
        result = []

        @enum_func
        def receive(handle, dc, rect, data):
            info = MonitorInfo()
            info.size = C.sizeof(info)
            if read(handle, C.byref(info)):
                def bounds(r):
                    return (r.left, r.top, r.right - r.left, r.bottom - r.top)
                result.append((info.device, bool(info.flags & 1), bounds(info.monitor), bounds(info.work)))
            return True

        _bind(user, "EnumDisplayMonitors", W.BOOL, W.HDC, C.c_void_p, enum_func, W.LPARAM)(
            None, None, receive, 0)
        if result:
            return result
    if sdl is None:
        return []

    class Rect(C.Structure):
        _fields_ = [(key, C.c_int) for key in ("x", "y", "w", "h")]

    identifier = C.c_uint32
    displays = _bind(sdl, "SDL_GetDisplays", C.POINTER(identifier), C.POINTER(C.c_int))
    primary = _bind(sdl, "SDL_GetPrimaryDisplay", identifier)()
    name = _bind(sdl, "SDL_GetDisplayName", C.c_char_p, identifier)
    bounds = _bind(sdl, "SDL_GetDisplayBounds", C.c_bool, identifier, C.POINTER(Rect))
    usable = _bind(sdl, "SDL_GetDisplayUsableBounds", C.c_bool, identifier, C.POINTER(Rect))
    free = _bind(sdl, "SDL_free", None, C.c_void_p)
    count = C.c_int()
    ids = displays(C.byref(count))
    if not ids:
        return []
    try:
        result = []
        for i in range(count.value):
            display = ids[i]
            r = Rect()
            if bounds(display, C.byref(r)):
                monitor = (r.x, r.y, r.w, r.h)
                work = (r.x, r.y, r.w, r.h) if usable(display, C.byref(r)) else monitor
                result.append(((name(display) or b"").decode("utf-8", "replace"),
                               display == primary, monitor, work))
        return result
    finally:
        free(ids)


def with_window_message_rect(address, visit):
    """Read and optionally update the RECT sent by WM_SIZING or WM_MOVING."""
    if C is None or os.name != "nt" or not address:
        return False
    from ctypes import wintypes as W

    rect = W.RECT.from_address(address)
    updated = visit((rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top))
    if updated is None:
        return False
    x, y, width, height = updated
    rect.left, rect.top, rect.right, rect.bottom = x, y, x + width, y + height
    return True


def window_rect(hwnd, client=False, *, screen=False):
    if C is None or os.name != "nt" or not hwnd:
        return None
    from ctypes import wintypes as W

    rect = W.RECT()
    name = "GetClientRect" if client else "GetWindowRect"
    if _bind(C.windll.user32, name, W.BOOL, W.HWND, C.POINTER(W.RECT))(hwnd, C.byref(rect)):
        width, height = rect.right - rect.left, rect.bottom - rect.top
        if client and screen:
            origin = W.POINT()
            if not _bind(C.windll.user32, "ClientToScreen", W.BOOL, W.HWND, C.POINTER(W.POINT))(
                    hwnd, C.byref(origin)):
                return
            return origin.x, origin.y, width, height
        return rect.left, rect.top, width, height


def window_frame_size(hwnd, width, height):
    from ctypes import wintypes as W

    return bool(_bind(C.windll.user32, "SetWindowPos", W.BOOL, W.HWND, W.HWND,
                      *([C.c_int] * 4), W.UINT)(hwnd, None, 0, 0, width, height, 0x216))


def window_style_flag(hwnd, flag, enabled=None):
    from ctypes import wintypes as W

    user = C.windll.user32
    style = _bind(user, "GetWindowLongW", W.LONG, W.HWND, C.c_int)(hwnd, -16)
    if enabled is not None:
        updated = style | flag if enabled else style & ~flag
        if updated != style:
            _bind(user, "SetWindowLongW", W.LONG, W.HWND, C.c_int, W.LONG)(hwnd, -16, updated)
    return int(bool(style & flag))


def map_virtual_key(code, map_type):
    from ctypes import wintypes as W

    return _bind(C.windll.user32, "MapVirtualKeyA", W.UINT, W.UINT, W.UINT)(code, map_type)


def clip_window_cursor(bounds):
    from ctypes import wintypes as W

    rect = None
    if bounds is not None:
        x, y, width, height = bounds
        rect = W.RECT(x, y, x + width, y + height)
    return bool(_bind(C.windll.user32, "ClipCursor", W.BOOL, C.POINTER(W.RECT))(
        C.byref(rect) if rect is not None else None))


def native_window_find(title, classname, parent, after):
    from ctypes import wintypes as W

    return _bind(C.windll.user32, "FindWindowExW", W.HWND, W.HWND, W.HWND, W.LPCWSTR, W.LPCWSTR)(
        parent, after, classname, title) or 0


def native_window_cursor(resource, module):
    from ctypes import wintypes as W

    if isinstance(resource, str):
        name = C.cast(C.c_wchar_p(resource), C.c_void_p)
    else:
        if resource < 0:
            resource = {-3: 32515, -4: 32513, -5: 32640, -6: 32643, -7: 32645, -8: 32642,
                        -9: 32644, -10: 32516, -11: 32514, -18: 32648, -20: 32651,
                        -21: 32649, -22: 32646}.get(resource, 32512)
        name = C.c_void_p(resource & 0xffff)
    return _bind(C.windll.user32, "LoadCursorW", W.HANDLE, W.HINSTANCE, C.c_void_p)(module, name) or 0


def window_class_handle(hwnd, index, value=None):
    from ctypes import wintypes as W

    user = C.windll.user32
    suffix = "LongPtrW" if C.sizeof(C.c_void_p) == 8 else "LongW"
    if value is None:
        return _bind(user, "GetClass" + suffix, C.c_size_t, W.HWND, C.c_int)(hwnd, index)
    if isinstance(value, str):
        brush = {"WHITE": 0, "LTGRAY": 1, "GRAY": 2, "DKGRAY": 3, "BLACK": 4}[value]
        value = _bind(C.windll.gdi32, "GetStockObject", W.HANDLE, C.c_int)(brush)
    return _bind(user, "SetClass" + suffix, C.c_size_t, W.HWND, C.c_int, C.c_ssize_t)(hwnd, index, value)


def window_dpi_awareness(mode):
    from ctypes import wintypes as W

    try:
        adjust = _bind(C.windll.user32, "SetThreadDpiAwarenessContext", W.HANDLE, W.HANDLE)
    except AttributeError:
        return 0
    previous = adjust(mode)
    return C.c_ssize_t(previous).value if previous else 0


def reset_window_ime(hwnd, enable):
    from ctypes import wintypes as W

    return int(bool(_bind(C.windll.imm32, "ImmAssociateContextEx", W.BOOL, W.HWND, W.HANDLE, W.DWORD)(
        hwnd, None, 0x10 if enable else 0x20)))


def window_device_notification(hwnd, guid):
    from ctypes import wintypes as W
    from uuid import UUID

    class Interface(C.Structure):
        _fields_ = [("size", W.DWORD), ("device_type", W.DWORD), ("reserved", W.DWORD),
                    ("guid", C.c_uint8 * 16), ("name", W.WCHAR)]

    key = UUID("4d1e55b2-f16f-11cf-88cb-001111000030") if guid is None else UUID(bytes=guid)
    specs = Interface(size=C.sizeof(Interface), device_type=5, guid=(C.c_uint8 * 16).from_buffer_copy(key.bytes_le))
    return _bind(C.windll.user32, "RegisterDeviceNotificationW", W.HANDLE, W.HWND, C.c_void_p,
                 W.DWORD)(hwnd, C.byref(specs), 0)


def unregister_device_notification(handle):
    from ctypes import wintypes as W

    _bind(C.windll.user32, "UnregisterDeviceNotification", W.BOOL, W.HANDLE)(handle)


def is_interface_notification(address):
    if not address:
        return False
    from ctypes import wintypes as W

    kernel = C.windll.kernel32
    process = _bind(kernel, "GetCurrentProcess", W.HANDLE)()
    read = _bind(kernel, "ReadProcessMemory", W.BOOL, W.HANDLE, C.c_void_p,
                 C.c_void_p, C.c_size_t, C.POINTER(C.c_size_t))
    header = (W.DWORD * 3)()
    return bool(read(process, address, C.byref(header), C.sizeof(header), None)
                and header[0] >= 28 and header[1] == 5)


def window_placement(hwnd, changes=None):
    if C is None or os.name != "nt" or not hwnd:
        return None
    from ctypes import wintypes as W

    class Placement(C.Structure):
        _fields_ = [("length", W.UINT), ("flags", W.UINT), ("showCmd", W.UINT),
                    ("min", W.POINT), ("max", W.POINT), ("normal", W.RECT)]

    user = C.windll.user32
    spec = Placement()
    spec.length = C.sizeof(spec)
    if not _bind(user, "GetWindowPlacement", W.BOOL, W.HWND, C.POINTER(Placement))(hwnd, C.byref(spec)):
        return None
    fields = {"flags": (spec, "flags"), "showCmd": (spec, "showCmd"),
              "minLeft": (spec.min, "x"), "minTop": (spec.min, "y"),
              "maxLeft": (spec.max, "x"), "maxTop": (spec.max, "y"),
              **{"normal" + key.title(): (spec.normal, key) for key in ("left", "top", "right", "bottom")}}
    if changes is None:
        return {key: getattr(obj, name) for key, (obj, name) in fields.items()}
    for key, (obj, name) in fields.items():
        if key in changes:
            setattr(obj, name, changes[key])
    return int(bool(_bind(user, "SetWindowPlacement", W.BOOL, W.HWND, C.POINTER(Placement))(hwnd, C.byref(spec))))


def window_order(hwnd, order):
    if C is None or os.name != "nt" or not hwnd:
        return 0
    from ctypes import wintypes as W

    return int(bool(_bind(C.windll.user32, "SetWindowPos", W.BOOL, W.HWND, W.HWND,
                          *([C.c_int] * 4), W.UINT)(hwnd, order, 0, 0, 0, 0, 0x13)))


def show_window(hwnd, operation):
    if C is None or os.name != "nt" or not hwnd:
        return 0
    from ctypes import wintypes as W

    return int(bool(_bind(C.windll.user32, "ShowWindow", W.BOOL, W.HWND, C.c_int)(hwnd, operation)))


def window_showing(hwnd, minimized):
    if C is None or os.name != "nt" or not hwnd:
        return 0
    from ctypes import wintypes as W

    return int(bool(_bind(C.windll.user32, "IsIconic" if minimized else "IsZoomed", W.BOOL, W.HWND)(hwnd)))


def window_cursor_position(position=None):
    if C is None or os.name != "nt":
        return None
    from ctypes import wintypes as W

    if position is not None:
        return int(bool(_bind(C.windll.user32, "SetCursorPos", W.BOOL, C.c_int, C.c_int)(*position)))
    point = W.POINT()
    if _bind(C.windll.user32, "GetCursorPos", W.BOOL, C.POINTER(W.POINT))(C.byref(point)):
        return point.x, point.y


def window_icon(hwnd, data=None, icons=None):
    if C is None or os.name != "nt" or not hwnd:
        return None
    from ctypes import wintypes as W

    user = C.windll.user32
    replace = _bind(user, "SendMessageW", C.c_ssize_t, W.HWND, W.UINT, W.WPARAM, W.LPARAM)
    destroy = _bind(user, "DestroyIcon", W.BOOL, W.HANDLE)
    if data is None:
        if icons is not None:
            for index, (previous, handle) in enumerate(icons):
                if handle:
                    # SDL or another plugin may have changed the icon since installation.
                    if replace(hwnd, 0x7f, index, 0) == handle:
                        replace(hwnd, 0x80, index, previous)
                    destroy(handle)
        return None
    with NamedTemporaryFile(suffix=".ico", delete=False) as file:
        file.write(data)
    loaded = []
    try:
        load = _bind(user, "LoadImageW", W.HANDLE, W.HINSTANCE, W.LPCWSTR, W.UINT,
                     C.c_int, C.c_int, W.UINT)
        metrics = _bind(user, "GetSystemMetrics", C.c_int, C.c_int)
        for wx, hx in ((49, 50), (11, 12)):
            icon = load(None, file.name, 1, metrics(wx), metrics(hx), 0x10)
            if not icon:
                for handle in loaded:
                    destroy(handle)
                return None
            loaded.append(icon)
    finally:
        Path(file.name).unlink()
    return tuple((replace(hwnd, 0x80, index, handle), handle) for index, handle in enumerate(loaded))


def window_system_menu(hwnd, entries=None, *, refresh=False):
    if C is None or os.name != "nt" or not hwnd:
        return 0
    from ctypes import wintypes as W

    user = C.windll.user32
    get = _bind(user, "GetSystemMenu", W.HMENU, W.HWND, W.BOOL)
    if entries is None:
        get(hwnd, True)
        return 0
    if not refresh:
        get(hwnd, True)
    class MenuItemInfo(C.Structure):
        _fields_ = [("size", W.UINT), ("mask", W.UINT), ("kind", W.UINT), ("state", W.UINT),
                    ("identifier", W.UINT), ("submenu", W.HMENU), ("checked", W.HBITMAP),
                    ("unchecked", W.HBITMAP), ("data", C.c_size_t), ("text", W.LPCWSTR),
                    ("length", W.UINT), ("bitmap", W.HBITMAP)]

    insert = _bind(user, "InsertMenuItemW", W.BOOL, W.HMENU, W.UINT, W.BOOL, C.POINTER(MenuItemInfo))
    create = _bind(user, "CreatePopupMenu", W.HMENU)
    destroy = _bind(user, "DestroyMenu", W.BOOL, W.HMENU)
    length = _bind(user, "GetMenuItemCount", C.c_int, W.HMENU)
    marker = 0x72706b72

    def populate(menu, specs):
        if not menu:
            return 0
        count = 0
        for command, caption, fields, children in specs:
            data = MenuItemInfo(size=C.sizeof(MenuItemInfo), mask=0x121, data=marker)
            if caption == "-":
                data.kind = 0x800
            else:
                data.mask |= 0x40
                data.text = caption
                if fields["group"] > 0:
                    data.kind |= 0x200
                if fields["checked"]:
                    data.state |= 8
                if not fields["enabled"]:
                    data.state |= 3
                if fields["break"]:
                    data.kind |= 0x20 if fields["break"] > 0 else 0x40
                if children:
                    sub = create()
                    if populate(sub, children):
                        data.mask |= 4
                        data.submenu = sub
                    elif sub:
                        destroy(sub)
                if not data.submenu:
                    data.mask |= 2
                    data.identifier = command
            position = fields["insertPos"]
            by_position = position >= 0 or fields["insertID"] < 0
            if position < 0:
                position = length(menu) if by_position else fields["insertID"]
            if insert(menu, position, by_position, C.byref(data)):
                count += 1
            elif data.submenu:
                destroy(data.submenu)
        return count

    menu = get(hwnd, False)
    if refresh and menu:
        inspect = _bind(user, "GetMenuItemInfoW", W.BOOL, W.HMENU, W.UINT, W.BOOL, C.POINTER(MenuItemInfo))
        delete = _bind(user, "DeleteMenu", W.BOOL, W.HMENU, W.UINT, W.UINT)
        for index in reversed(range(length(menu))):
            data = MenuItemInfo(size=C.sizeof(MenuItemInfo), mask=0x20)
            if inspect(menu, index, True, C.byref(data)) and data.data == marker:
                delete(menu, index, 0x400)  # MF_BYPOSITION
    return populate(menu, entries)


def default_window_message(hwnd, message, wp, lp):
    if C is None or os.name != "nt" or not hwnd:
        return 0
    from ctypes import wintypes as W

    return _bind(C.windll.user32, "DefWindowProcW", C.c_ssize_t, W.HWND, W.UINT,
                 W.WPARAM, W.LPARAM)(hwnd, message, wp, lp)


def window_hotkey(hwnd, identifier, key=0, modifiers=0):
    if C is None or os.name != "nt" or not hwnd:
        return False
    from ctypes import wintypes as W

    if key:
        return bool(_bind(C.windll.user32, "RegisterHotKey", W.BOOL, W.HWND, C.c_int,
                          W.UINT, W.UINT)(hwnd, identifier, modifiers, key))
    return bool(_bind(C.windll.user32, "UnregisterHotKey", W.BOOL, W.HWND, C.c_int)(hwnd, identifier))


def track_nonclient_leave(hwnd):
    if C is None or os.name != "nt" or not hwnd:
        return
    from ctypes import wintypes as W

    class Track(C.Structure):
        _fields_ = [("size", W.DWORD), ("flags", W.DWORD), ("window", W.HWND), ("time", W.DWORD)]

    request = Track(C.sizeof(Track), 0x12, hwnd, 0)
    _bind(C.windll.user32, "TrackMouseEvent", W.BOOL, C.POINTER(Track))(C.byref(request))


def window_metric(index):
    from ctypes import wintypes as W

    return _bind(C.windll.user32, "GetSystemMetrics", C.c_int, C.c_int)(index)


def window_cpu_flags():
    from ctypes import wintypes as W
    import winreg

    vendor = 0
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
            ident, _ = winreg.QueryValueEx(key, "VendorIdentifier")
            vendor = {"GenuineIntel": 0x10, "AuthenticAMD": 0x20}.get(ident, 0)
    except OSError:
        pass
    query = _bind(C.windll.kernel32, "IsProcessorFeaturePresent", W.BOOL, W.DWORD)
    if not vendor:
        return 0
    features = 0 if query(1) else 0x10000
    for system, krkr in ((3, 0x00020000), (6, 0x00080000), (7, 0x00040000),
                         (8, 0x01000000), (10, 0x00800000), (13, 0x02000000),
                         (36, 0x04000000), (37, 0x08000000), (38, 0x10000000),
                         (39, 0x40000000), (40, 0x80000000)):
        if query(system):
            features |= krkr
    return vendor | features


def window_double_click_time():
    from ctypes import wintypes as W

    return _bind(C.windll.user32, "GetDoubleClickTime", W.UINT)()


def window_hit_test(hwnd, x, y):
    if not hwnd or C is None or os.name != "nt":
        return 0
    from ctypes import wintypes as W

    bounds = window_rect(hwnd)
    if bounds is None or not (bounds[0] <= x < bounds[0] + bounds[2] and bounds[1] <= y < bounds[1] + bounds[3]):
        return 0
    return _bind(C.windll.user32, "SendMessageW", C.c_ssize_t, W.HWND, W.UINT, W.WPARAM, W.LPARAM)(
        hwnd, 0x84, 0, ((y & 0xffff) << 16) | (x & 0xffff))


@contextmanager
def rgba_window_bitmap(image, limit=None, premultiply=True):
    """Create a top-down, 32-bit DIB for rendering owned window images."""
    from ctypes import wintypes as W

    width, height = image.width, image.height
    data = image.rgba
    if limit and (width > limit[0] or height > limit[1]):
        ratio = min(limit[0] / width, limit[1] / height)
        new_w, new_h = max(1, int(width * ratio)), max(1, int(height * ratio))
        source, resized = memoryview(data), bytearray(new_w * new_h * 4)
        for y in range(new_h):
            row = (y * height // new_h) * width
            for x in range(new_w):
                origin = (row + x * width // new_w) * 4
                offset = (y * new_w + x) * 4
                resized[offset:offset + 4] = source[origin:origin + 4]
        data, width, height = resized, new_w, new_h
    if not 0 < width <= 16384 or not 0 < height <= 16384 or len(data) != width * height * 4:
        raise ValueError("Invalid WindowEx bitmap dimensions")
    header = struct.pack("<IiiHHIIiiII", 40, width, -height, 1, 32, 0, len(data), 0, 0, 0, 0)
    pixels = C.c_void_p()
    gdi = C.windll.gdi32
    create = _bind(gdi, "CreateDIBSection", W.HBITMAP, W.HDC, C.c_char_p, W.UINT,
                   C.POINTER(C.c_void_p), W.HANDLE, W.DWORD)
    handle = create(None, header, 0, C.byref(pixels), None, 0)
    if not handle:
        raise OSError("Could not allocate the WindowEx bitmap")
    try:
        bgra = bytearray(data)
        bgra[0::4], bgra[2::4] = bgra[2::4], bgra[0::4]
        if premultiply and any(alpha != 255 for alpha in bgra[3::4]):
            for offset in range(0, len(bgra), 4):
                for channel in range(offset, offset + 3):
                    bgra[channel] = (bgra[channel] * bgra[offset + 3] + 127) // 255
        C.memmove(pixels, bytes(bgra), len(bgra))
        yield handle, width, height
    finally:
        _bind(gdi, "DeleteObject", W.BOOL, W.HGDIOBJ)(handle)


def dwm_window_attribute(hwnd, attr, value):
    if C is None or os.name != "nt" or not hwnd:
        return False
    from ctypes import wintypes as W

    dwm = C.windll.dwmapi
    set_attr = _bind(dwm, "DwmSetWindowAttribute", C.c_long, W.HWND, W.DWORD, C.c_void_p, W.DWORD)
    data = W.DWORD(value)
    return set_attr(hwnd, attr, C.byref(data), C.sizeof(data)) >= 0


def set_iconic_preview(hwnd, enabled):
    if C is None or os.name != "nt" or not hwnd:
        return False
    from ctypes import wintypes as W

    results = [dwm_window_attribute(hwnd, attr, int(enabled)) for attr in (7, 10)]
    if all(results):
        _bind(C.windll.dwmapi, "DwmInvalidateIconicBitmaps", C.c_long, W.HWND)(hwnd)
        return True
    if enabled:
        for attr, changed in zip((7, 10), results):
            if changed:
                dwm_window_attribute(hwnd, attr, 0)
    return False


def render_iconic_preview(hwnd, image, message, size):
    from ctypes import wintypes as W

    dwm = C.windll.dwmapi
    thumbnail = message == 0x323
    with rgba_window_bitmap(image, (max(1, size >> 16), max(1, size & 0xffff)) if thumbnail else None) as (bitmap, _, _):
        if thumbnail:
            render = _bind(dwm, "DwmSetIconicThumbnail", C.c_long, W.HWND, W.HBITMAP, W.DWORD)
            return render(hwnd, bitmap, 0) == 0
        render = _bind(dwm, "DwmSetIconicLivePreviewBitmap", C.c_long, W.HWND, W.HBITMAP, C.c_void_p, W.DWORD)
        return render(hwnd, bitmap, None, 0) == 0


class WindowOverlay:
    """A click-through layered window owned by the game window."""

    def __init__(self, owner):
        from ctypes import wintypes as W

        self.owner = owner
        self.handle = 0
        self.image = None
        self.x = self.y = 0
        self.user = C.windll.user32
        self.W = W
        instance = _bind(C.windll.kernel32, "GetModuleHandleW", W.HMODULE, W.LPCWSTR)(None)
        create = _bind(self.user, "CreateWindowExW", W.HWND, W.DWORD, W.LPCWSTR, W.LPCWSTR,
                       W.DWORD, *([C.c_int] * 4), W.HWND, W.HMENU, W.HINSTANCE, C.c_void_p)
        self.handle = create(0x080800a0, "Static", "", 0x80000000, 0, 0, 0, 0, owner, None, instance, None)
        if not self.handle:
            raise OSError("Could not create the WindowEx overlay")

    def close(self):
        if self.handle:
            handle, self.handle = self.handle, 0
            _bind(self.user, "DestroyWindow", self.W.BOOL, self.W.HWND)(handle)
        self.image = None

    def hide(self):
        show_window(self.handle, 0)

    def refresh(self):
        W, user = self.W, self.user
        if not self.image or not self.handle:
            return
        if window_showing(self.owner, True) or not _bind(user, "IsWindowVisible", W.BOOL, W.HWND)(self.owner):
            self.hide()
            return

        class Blend(C.Structure):
            _fields_ = [(key, W.BYTE) for key in ("operation", "flags", "alpha", "format")]

        gdi = C.windll.gdi32
        dc = _bind(gdi, "CreateCompatibleDC", W.HDC, W.HDC)(None)
        if not dc:
            raise OSError("Could not create the WindowEx overlay device context")
        try:
            with rgba_window_bitmap(self.image) as (bitmap, width, height):
                select = _bind(gdi, "SelectObject", W.HGDIOBJ, W.HDC, W.HGDIOBJ)
                old = select(dc, bitmap)
                try:
                    point, source = W.POINT(self.x, self.y), W.POINT()
                    size = W.SIZE(width, height)
                    _bind(user, "ClientToScreen", W.BOOL, W.HWND, C.POINTER(W.POINT))(self.owner, C.byref(point))
                    update = _bind(user, "UpdateLayeredWindow", W.BOOL, W.HWND, W.HDC, C.POINTER(W.POINT),
                                   C.POINTER(W.SIZE), W.HDC, C.POINTER(W.POINT), W.COLORREF, C.POINTER(Blend), W.DWORD)
                    if not update(self.handle, None, C.byref(point), C.byref(size), dc, C.byref(source),
                                  0, C.byref(Blend(0, 0, 255, 1)), 2):
                        raise OSError("Could not update the WindowEx overlay")
                    show_window(self.handle, 8)
                finally:
                    select(dc, old)
        finally:
            _bind(gdi, "DeleteDC", W.BOOL, W.HDC)(dc)


def get_fullscreen_modes(sdl):
    if C is None or sdl is None:
        return []

    class DisplayMode(C.Structure):
        _fields_ = [("display", C.c_uint32), ("format", C.c_uint32), ("width", C.c_int), ("height", C.c_int)]

    primary = _bind(sdl, "SDL_GetPrimaryDisplay", C.c_uint32)()
    count = C.c_int()
    enumerate_modes = _bind(sdl, "SDL_GetFullscreenDisplayModes", C.POINTER(C.POINTER(DisplayMode)),
                            C.c_uint32, C.POINTER(C.c_int))
    modes = enumerate_modes(primary, C.byref(count))
    if not modes:
        return []
    try:
        return [(entry.width, entry.height, (entry.format & 0xff) * 8)
                for entry in (modes[i].contents for i in range(count.value))]
    finally:
        _bind(sdl, "SDL_free", None, C.c_void_p)(modes)


def set_window_mask_region(hwnd, region):
    if not hwnd or os.name != "nt":
        return
    from ctypes import wintypes as W

    apply_region = _bind(C.windll.user32, "SetWindowRgn", C.c_int, W.HWND, W.HRGN, W.BOOL)
    if region is None:
        apply_region(hwnd, None, True)
        return
    width, height, alpha = region
    data = bytearray(32)
    for y in range(height):
        for run in re.finditer(rb"\xff+", alpha[y * width:(y + 1) * width]):
            data.extend(struct.pack("=iiii", run.start(), y, run.end(), y + 1))
    if len(data) > 32:
        size = len(data) - 32
        struct.pack_into("=IIIIiiii", data, 0, 32, 1, size // 16, size, 0, 0, width, height)
        create = _bind(C.windll.gdi32, "ExtCreateRegion", W.HRGN, C.c_void_p, W.DWORD, C.c_char_p)
        handle = create(None, len(data), bytes(data))
    else:
        create = _bind(C.windll.gdi32, "CreateRectRgn", W.HRGN, *([C.c_int] * 4))
        handle = create(0, 0, 0, 0)
    if handle and not apply_region(hwnd, handle, True):
        _bind(C.windll.gdi32, "DeleteObject", W.BOOL, W.HGDIOBJ)(handle)


def set_window_client_edge(hwnd, enabled):
    """Set the sunken Win32 frame while preserving the client dimensions."""
    if not hwnd or C is None or os.name != "nt":
        return None
    from ctypes import wintypes as W

    user = C.WinDLL("user32", use_last_error=True)
    read_style = _bind(user, "GetWindowLongW", W.LONG, W.HWND, C.c_int)
    write_style = _bind(user, "SetWindowLongW", W.LONG, W.HWND, C.c_int, W.LONG)
    window_rect = _bind(user, "GetClientRect", W.BOOL, W.HWND, C.POINTER(W.RECT))
    position = _bind(user, "SetWindowPos", W.BOOL, W.HWND, W.HWND, C.c_int, C.c_int,
                     C.c_int, C.c_int, W.UINT)
    if not _bind(user, "IsWindow", W.BOOL, W.HWND)(hwnd):
        return None
    ex_style = read_style(hwnd, -20)
    bit = 0x0200  # WS_EX_CLIENTEDGE
    previous = bool(ex_style & bit)
    if previous == bool(enabled):
        return previous
    rect = W.RECT()
    if not window_rect(hwnd, C.byref(rect)):
        return None
    style = read_style(hwnd, -16)
    new_style = (ex_style | bit) if enabled else (ex_style & ~bit)
    has_menu = bool(_bind(user, "GetMenu", W.HMENU, W.HWND)(hwnd))
    if hasattr(user, "AdjustWindowRectExForDpi"):
        dpi = _bind(user, "GetDpiForWindow", W.UINT, W.HWND)(hwnd)
        adjust = _bind(user, "AdjustWindowRectExForDpi", W.BOOL, C.POINTER(W.RECT), W.DWORD,
                       W.BOOL, W.DWORD, W.UINT)
        adjusted = adjust(C.byref(rect), style, has_menu, new_style, dpi or 96)
    else:
        adjust = _bind(user, "AdjustWindowRectEx", W.BOOL, C.POINTER(W.RECT), W.DWORD, W.BOOL, W.DWORD)
        adjusted = adjust(C.byref(rect), style, has_menu, new_style)
    C.set_last_error(0)
    if not write_style(hwnd, -20, new_style) and C.get_last_error():
        return None
    flags = 0x0002 | 0x0004 | 0x0010 | 0x0020  # no move, no z-order, no activation, frame changed
    if not adjusted or _bind(user, "IsZoomed", W.BOOL, W.HWND)(hwnd):
        flags |= 0x0001  # SWP_NOSIZE
    position(hwnd, None, 0, 0, rect.right - rect.left, rect.bottom - rect.top, flags)
    return previous


WINDOW_DETACH = 0x400 + 106
WINDOW_ATTACH = 0x400 + 107


def set_window_message_dispatch(hwnd, dispatch, on_close=None):
    if not hwnd or os.name != "nt":
        return None
    from ctypes import WINFUNCTYPE, wintypes as W

    proc = WINFUNCTYPE(C.c_ssize_t, W.HWND, W.UINT, W.WPARAM, W.LPARAM, C.c_size_t, C.c_size_t)
    fallback = _bind(C.windll.comctl32, "DefSubclassProc", C.c_ssize_t, W.HWND, W.UINT, W.WPARAM, W.LPARAM)
    remove = _bind(C.windll.comctl32, "RemoveWindowSubclass", W.BOOL, W.HWND, proc, C.c_size_t)
    installed = False

    def close():
        nonlocal installed
        if installed:
            installed = False
            remove(hwnd, receive, id(receive))
            if on_close is not None:
                on_close()

    @proc
    def receive(window, message, wparam, lparam, identifier, context):
        if message == 0x0082:  # WM_NCDESTROY
            close()
        else:
            result = dispatch(message, wparam, lparam)
            if result is not None:
                return result
        return fallback(window, message, wparam, lparam)

    install = _bind(C.windll.comctl32, "SetWindowSubclass", W.BOOL, W.HWND, proc, C.c_size_t, C.c_size_t)
    installed = install(hwnd, receive, id(receive), 0)
    return close if installed else None


def load_windows_cursor(data):
    from ctypes import wintypes as W

    suffix = ".ani" if data[:4] == b"RIFF" else ".cur"
    with NamedTemporaryFile(suffix=suffix, delete=False) as storage:
        storage.write(data)
    try:
        load = _bind(C.windll.user32, "LoadCursorFromFileW", W.HANDLE, W.LPCWSTR)
        cursor = load(storage.name)
        if not cursor:
            raise ValueError("Cannot load cursor image")
        return cursor
    finally:
        Path(storage.name).unlink()


def set_windows_cursor(cursor):
    from ctypes import wintypes as W

    _bind(C.windll.user32, "SetCursor", W.HANDLE, W.HANDLE)(cursor)


def release_cursors(sdl, cursors, windows_cursors):
    if sdl is not None and cursors:
        default = _bind(sdl, "SDL_GetDefaultCursor", C.c_void_p)()
        _bind(sdl, "SDL_SetCursor", C.c_bool, C.c_void_p)(default)
        destroy = _bind(sdl, "SDL_DestroyCursor", None, C.c_void_p)
        for cursor in cursors:
            if cursor:
                destroy(cursor)
    if windows_cursors and os.name == "nt":
        from ctypes import wintypes as W

        set_windows_cursor(None)
        destroy = _bind(C.windll.user32, "DestroyCursor", W.BOOL, W.HANDLE)
        for cursor in windows_cursors:
            destroy(cursor)


_SYSTEM_CURSORS = {
    -3: 3, -4: 1, -5: 9, -6: 6, -7: 8, -8: 5, -9: 7, -10: 0, -11: 2,
    -18: 10, -21: 11, -22: 9,
}


def _static_cursor(data):
    if len(data) < 22 or data[:4] not in (b"\0\0\1\0", b"\0\0\2\0"):
        raise ValueError("Invalid static cursor")
    x, y, length, offset = struct.unpack_from("<HHII", data, 10)
    if data[2] == 1:
        x = y = 0
    image = data[offset:offset + length]
    if image.startswith(b"\x89PNG\r\n\x1a\n"):
        width, height, pixels = decode_png(image)
        rgba = bytes(value for pixel in pixels for value in pixel)
    else:
        if len(image) < 40:
            raise ValueError("Truncated cursor bitmap")
        header, width, full_height, planes, depth, compression = struct.unpack_from("<IiiHHI", image)
        height = full_height // 2
        if depth not in (24, 32) or compression or not (0 < width <= 256 and 0 < height <= 256):
            raise ValueError("Unsupported cursor bitmap layout")
        stride = ((width * depth + 31) // 32) * 4
        mask_offset = header + stride * height
        if header < 40 or mask_offset > len(image):
            raise ValueError("Truncated cursor bitmap")
        rgba = bytearray(width * height * 4)
        step = depth // 8
        for row in range(height):
            for col in range(width):
                src = header + row * stride + col * step
                dst = ((height - row - 1) * width + col) * 4
                blue, green, red = image[src:src + 3]
                rgba[dst:dst + 4] = bytes((red, green, blue, image[src + 3] if step == 4 else 0))
        if not any(rgba[3::4]):
            mask_stride = ((width + 31) // 32) * 4
            for row in range(height):
                for col in range(width):
                    src = mask_offset + row * mask_stride + col // 8
                    dst = ((height - row - 1) * width + col) * 4 + 3
                    rgba[dst] = 0 if src < len(image) and image[src] & (128 >> (col % 8)) else 255
    return width, height, x, y, bytes(rgba)


def load_cursor(sdl, data):
    width, height, x, y, rgba = _static_cursor(data)
    if sdl is None:
        return None
    # SDL_PIXELFORMAT_ABGR8888 is RGBA byte order on little-endian hosts.
    surface = _bind(sdl, "SDL_CreateSurfaceFrom", C.c_void_p, C.c_int, C.c_int,
                    C.c_uint32, C.c_void_p, C.c_int)(width, height, 0x16762004, rgba, width * 4)
    if not surface:
        raise ValueError("Cannot create cursor surface")
    try:
        cursor = _bind(sdl, "SDL_CreateColorCursor", C.c_void_p, C.c_void_p, C.c_int, C.c_int)(surface, x, y)
        if not cursor:
            raise ValueError("Cannot create color cursor")
        return cursor
    finally:
        _bind(sdl, "SDL_DestroySurface", None, C.c_void_p)(surface)


def set_cursor(sdl, cursors, cursor):
    if sdl is None:
        return
    if cursor not in cursors:
        cursors[cursor] = _bind(sdl, "SDL_CreateSystemCursor", C.c_void_p, C.c_int)(_SYSTEM_CURSORS.get(cursor, 0))
    _bind(sdl, "SDL_SetCursor", C.c_bool, C.c_void_p)(cursors[cursor])
