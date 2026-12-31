"""WindowEx display queries, window controls and extended events."""

import os
import re
from weakref import WeakKeyDictionary

from . import PythonPlugin
from .tjs import NULL, NativeClass, NativeFunction, TjsArray, TjsObject, TjsRuntimeError, to_bool, to_int, to_str


_NOTIFICATIONS = dict({
    **dict(zip(("NULL", "CREATE", "DESTROY", "MOVE"), range(4))),
    **dict(zip(("SIZE", "ACTIVATE", "SETFOCUS", "KILLFOCUS"), range(5, 9))),
    **dict(zip(("KEYDOWN", "KEYUP", "CHAR", "DEADCHAR", "SYSKEYDOWN", "SYSKEYUP", "SYSCHAR", "SYSDEADCHAR"),
               range(0x100, 0x108))),
    **dict(zip(("NCMOUSEMOVE", "NCLBUTTONDOWN", "NCLBUTTONUP", "NCLBUTTONDBLCLK", "NCRBUTTONDOWN",
                "NCRBUTTONUP", "NCRBUTTONDBLCLK", "NCMBUTTONDOWN", "NCMBUTTONUP", "NCMBUTTONDBLCLK"),
               range(0xa0, 0xaa))),
    **dict(zip(("MOUSEMOVE", "LBUTTONDOWN", "LBUTTONUP", "LBUTTONDBLCLK", "RBUTTONDOWN", "RBUTTONUP",
                "RBUTTONDBLCLK", "MBUTTONDOWN", "MBUTTONUP", "MBUTTONDBLCLK", "MOUSEWHEEL", "XBUTTONDOWN",
                "XBUTTONUP", "XBUTTONDBLCLK", "MOUSEHWHEEL"), range(0x200, 0x20f))),
    }, ENABLE=0xa, SETREDRAW=0xb, SETTEXT=0xc, GETTEXT=0xd, GETTEXTLENGTH=0xe, PAINT=0xf, CLOSE=0x10,
    QUERYENDSESSION=0x11, QUIT=0x12, ERASEBKGND=0x14, SYSCOLORCHANGE=0x15, SHOWWINDOW=0x18,
    SETTINGCHANGE=0x1a, WININICHANGE=0x1a, ACTIVATEAPP=0x1c, CANCELMODE=0x1f, SETCURSOR=0x20,
    MOUSEACTIVATE=0x21, GETMINMAXINFO=0x24, DRAWITEM=0x2b, MEASUREITEM=0x2c, SETFONT=0x30, GETFONT=0x31,
    WINDOWPOSCHANGING=0x46, WINDOWPOSCHANGED=0x47, COPYDATA=0x4a, NOTIFY=0x4e, CONTEXTMENU=0x7b,
    STYLECHANGING=0x7c, STYLECHANGED=0x7d, DISPLAYCHANGE=0x7e, GETICON=0x7f, SETICON=0x80,
    NCCREATE=0x81, NCDESTROY=0x82, NCCALCSIZE=0x83, NCHITTEST=0x84, NCPAINT=0x85, NCACTIVATE=0x86,
    GETDLGCODE=0x87, INPUT=0xff, INITDIALOG=0x110, COMMAND=0x111, SYSCOMMAND=0x112, TIMER=0x113,
    HSCROLL=0x114, VSCROLL=0x115, INITMENU=0x116, INITMENUPOPUP=0x117, MENUSELECT=0x11f, MENUCHAR=0x120,
    ENTERMENULOOP=0x211, EXITMENULOOP=0x212, SIZING=0x214, CAPTURECHANGED=0x215, MOVING=0x216,
    POWERBROADCAST=0x218, DEVICECHANGE=0x219, ENTERSIZEMOVE=0x231, EXITSIZEMOVE=0x232, DROPFILES=0x233,
    NCMOUSEHOVER=0x2a0, MOUSEHOVER=0x2a1, NCMOUSELEAVE=0x2a2, MOUSELEAVE=0x2a3,
    CUT=0x300, COPY=0x301, PASTE=0x302, CLEAR=0x303, UNDO=0x304, HOTKEY=0x312,
    PRINT=0x317, PRINTCLIENT=0x318, APPCOMMAND=0x319, THEMECHANGED=0x31a, CLIPBOARDUPDATE=0x31d,
)
_NOTIFICATIONS.update(
    QUERYOPEN=0x13, ENDSESSION=0x16, CTLCOLOR=0x19, DEVMODECHANGE=0x1b, FONTCHANGE=0x1d, TIMECHANGE=0x1e,
    CHILDACTIVATE=0x22, QUEUESYNC=0x23, PAINTICON=0x26, ICONERASEBKGND=0x27, NEXTDLGCTL=0x28,
    SPOOLERSTATUS=0x2a, DELETEITEM=0x2d, VKEYTOITEM=0x2e, CHARTOITEM=0x2f, SETHOTKEY=0x32,
    GETHOTKEY=0x33, QUERYDRAGICON=0x37, COMPAREITEM=0x39, GETOBJECT=0x3d, COMPACTING=0x41,
    COMMNOTIFY=0x44, POWER=0x48, CANCELJOURNAL=0x4b, INPUTLANGCHANGEREQUEST=0x50, INPUTLANGCHANGE=0x51,
    TCARD=0x52, HELP=0x53, USERCHANGED=0x54, NOTIFYFORMAT=0x55, SYNCPAINT=0x88,
    NCXBUTTONDOWN=0xab, NCXBUTTONUP=0xac, NCXBUTTONDBLCLK=0xad,
    INPUT_DEVICE_CHANGE=0xfe, KEYFIRST=0x100, UNICHAR=0x109, KEYLAST=0x109,
    IME_STARTCOMPOSITION=0x10d, IME_ENDCOMPOSITION=0x10e, IME_COMPOSITION=0x10f, IME_KEYLAST=0x10f,
    ENTERIDLE=0x121, MENURBUTTONUP=0x122, MENUDRAG=0x123, MENUGETOBJECT=0x124, UNINITMENUPOPUP=0x125,
    MENUCOMMAND=0x126, CHANGEUISTATE=0x127, UPDATEUISTATE=0x128, QUERYUISTATE=0x129,
    CTLCOLORMSGBOX=0x132, CTLCOLOREDIT=0x133, CTLCOLORLISTBOX=0x134, CTLCOLORBTN=0x135,
    CTLCOLORDLG=0x136, CTLCOLORSCROLLBAR=0x137, CTLCOLORSTATIC=0x138,
    MOUSEFIRST=0x200, MOUSELAST=0x20e, PARENTNOTIFY=0x210, NEXTMENU=0x213,
    MDICREATE=0x220, MDIDESTROY=0x221, MDIACTIVATE=0x222, MDIRESTORE=0x223, MDINEXT=0x224,
    MDIMAXIMIZE=0x225, MDITILE=0x226, MDICASCADE=0x227, MDIICONARRANGE=0x228, MDIGETACTIVE=0x229,
    MDISETMENU=0x230, MDIREFRESHMENU=0x234, IME_SETCONTEXT=0x281, IME_NOTIFY=0x282, IME_CONTROL=0x283,
    IME_COMPOSITIONFULL=0x284, IME_SELECT=0x285, IME_CHAR=0x286, IME_REQUEST=0x288,
    IME_KEYDOWN=0x290, IME_KEYUP=0x291, WTSSESSION_CHANGE=0x2b1, TABLET_FIRST=0x2c0, TABLET_LAST=0x2df,
    RENDERFORMAT=0x305, RENDERALLFORMATS=0x306, DESTROYCLIPBOARD=0x307, DRAWCLIPBOARD=0x308,
    PAINTCLIPBOARD=0x309, VSCROLLCLIPBOARD=0x30a, SIZECLIPBOARD=0x30b, ASKCBFORMATNAME=0x30c,
    CHANGECBCHAIN=0x30d, HSCROLLCLIPBOARD=0x30e, QUERYNEWPALETTE=0x30f, PALETTEISCHANGING=0x310,
    PALETTECHANGED=0x311, DWMCOMPOSITIONCHANGED=0x31e, DWMNCRENDERINGCHANGED=0x31f,
    DWMCOLORIZATIONCOLORCHANGED=0x320, DWMWINDOWMAXIMIZEDCHANGE=0x321, GETTITLEBARINFOEX=0x33f,
    HANDHELDFIRST=0x358, HANDHELDLAST=0x35f, AFXFIRST=0x360, AFXLAST=0x37f,
    PENWINFIRST=0x380, PENWINLAST=0x38f,
)
_NOTIFICATION_NAMES = {number: name for name, number in reversed(tuple(_NOTIFICATIONS.items()))}
_METRICS = dict(CXSCREEN=0, CYSCREEN=1, CXVSCROLL=2, CYHSCROLL=3, CYCAPTION=4, CXBORDER=5,
                CYBORDER=6, CXDLGFRAME=7, CYDLGFRAME=8, CYVTHUMB=9, CXHTHUMB=10, CXICON=11,
                CYICON=12, CXCURSOR=13, CYCURSOR=14, CYMENU=15, CXFULLSCREEN=16, CYFULLSCREEN=17,
                CYKANJIWINDOW=18, MOUSEPRESENT=19, CYVSCROLL=20, CXHSCROLL=21, DEBUG=22, SWAPBUTTON=23,
                CXMIN=28, CYMIN=29, CXSIZE=30, CYSIZE=31, CXFRAME=32, CYFRAME=33, CXMINTRACK=34,
                CYMINTRACK=35, CXDOUBLECLK=36, CYDOUBLECLK=37, CXICONSPACING=38, CYICONSPACING=39,
                MENUDROPALIGNMENT=40, PENWINDOWS=41, DBCSENABLED=42, CMOUSEBUTTONS=43, SECURE=44,
                CXEDGE=45, CYEDGE=46, CXMINSPACING=47, CYMINSPACING=48, CXSMICON=49, CYSMICON=50,
                CYSMCAPTION=51, CXSMSIZE=52, CYSMSIZE=53, CXMENUSIZE=54, CYMENUSIZE=55, ARRANGE=56,
                CXMINIMIZED=57, CYMINIMIZED=58, CXMAXTRACK=59, CYMAXTRACK=60, CXMAXIMIZED=61,
                CYMAXIMIZED=62, NETWORK=63, CLEANBOOT=67, CXDRAG=68, CYDRAG=69, SHOWSOUNDS=70,
                CXMENUCHECK=71, CYMENUCHECK=72, SLOWMACHINE=73, MIDEASTENABLED=74, MOUSEWHEELPRESENT=75,
                XVIRTUALSCREEN=76, YVIRTUALSCREEN=77, CXVIRTUALSCREEN=78, CYVIRTUALSCREEN=79,
                CMONITORS=80, SAMEDISPLAYFORMAT=81, IMMENABLED=82, CXFOCUSBORDER=83, CYFOCUSBORDER=84,
                TABLETPC=86, MEDIACENTER=87, STARTER=88, SERVERR2=89, MOUSEHORIZONTALWHEELPRESENT=91,
                CXPADDEDBORDER=92, REMOTESESSION=0x1000, SHUTTINGDOWN=0x2000, REMOTECONTROL=0x2001,
                CXFIXEDFRAME=7, CYFIXEDFRAME=8, CXSIZEFRAME=32, CYSIZEFRAME=33)


def _signed_dword(number):
    return ((number + 0x80000000) & 0xffffffff) - 0x80000000


def _require(args, count, name):
    if len(args) < count:
        raise TjsRuntimeError(name + " requires " + str(count) + " argument(s)")
    return args


def _record(**fields):
    obj = TjsObject()
    for key, value in fields.items():
        obj.set(key, value)
    return obj


def _rect(bounds, **extra):
    return _record(**dict(zip(("x", "y", "w", "h"), bounds)), **extra)


def _overlap(first, second):
    x, y, w, h = first
    a, b, c, d = second
    left, top = max(x, a), max(y, b)
    return (left, top, max(0, min(x + w, a + c) - left), max(0, min(y + h, b + d) - top))


def _distance(first, second):
    x, y, w, h = first
    a, b, c, d = second
    return max(0, a - x - w, x - a - c) ** 2 + max(0, b - y - h, y - b - d) ** 2


def install(context):
    storage = context.storage
    windows = storage.supports_windows_host()
    tjs = context.tjs
    attached = {}
    busy = set()
    states = WeakKeyDictionary()
    icons = {}
    system_menus = {}
    overlays = {}
    previews = {}
    forced_previews = set()
    hotkeys = set()
    device_notifications = {}
    class_changes = {}
    cursor_clipped = False
    original_dpi = 0
    extended_menus = WeakKeyDictionary()
    breathing = False
    log_eval_errors = False

    def state(window):
        return states.setdefault(window, dict(move=False, resize=False, nonclient=False, hooks=set(), events=set()))

    def hwnd(window=None):
        if not windows or (window is not None and window is not context.main_window()):
            return 0
        return getattr(storage, "get_window_hwnd", lambda: 0)() or 0

    def call(window, name, args):
        callback = tjs.get_member(window, name, missing=None)
        if hasattr(callback, "call"):
            return tjs.call_function(callback, window, args)

    def add_receiver(window):
        if windows and window is not context.main_window():
            return
        if not windows or window in attached:
            return
        from ..tjs.window_host import default_window_message, track_nonclient_leave, with_window_message_rect

        def receive(msg, wp, lp, userdata):
            if window.invalid or msg in busy:
                return
            busy.add(msg)
            try:
                flags = state(window)
                if msg in flags["hooks"]:
                    if to_int(call(window, "onWindowsMessageHook",
                                   [msg, _signed_dword(wp), _signed_dword(lp), 0])):
                        return 0
                if msg in (0x323, 0x326) and hwnd(window) in previews:
                    from ..tjs.window_host import render_iconic_preview
                    if render_iconic_preview(hwnd(window), previews[hwnd(window)], msg, lp):
                        return 0
                overlay = overlays.get(hwnd(window))
                if overlay and msg in (3, 5, 0x18):
                    if (msg == 5 and wp == 1) or (msg == 0x18 and not wp):
                        overlay.hide()
                    else:
                        overlay.refresh()
                if msg == 0x112:  # WM_SYSCOMMAND
                    command = wp & 0xfff0
                    entry = system_menus.get(hwnd(window), {}).get(wp & 0xffff)
                    if entry is not None:
                        return 0 if to_int(call(window, "onExSystemMenuSelected", [entry])) else None
                    if ((command == 0xf000 and flags["resize"]) or
                            (command == 0xf010 and flags["move"])):
                        return 0
                    event = {0xf140: ("onScreenSave", []), 0xf170: ("onMonitorPower", [lp]),
                             0xf100: ("onStartKeyMenu", [_signed_dword(lp)])}.get(command)
                    if event and to_bool(call(window, *event)):
                        return 0
                if msg == 0x20 and flags["nonclient"]:
                    return 0 if to_int(call(window, "onNonCapMouseEvent",
                                            [lp & 0xffff, (lp >> 16) & 0xffff])) else None
                if msg == 0x84 and flags["resize"] and hwnd(window):
                    hit = default_window_message(hwnd(window), msg, wp, lp)
                    return 18 if 10 <= hit <= 17 else hit
                if msg == 0xa0 and "onNcMouseMove" in flags["events"]:
                    track_nonclient_leave(hwnd(window))
                    call(window, "onNcMouseMove", [lp & 0xffff, (lp >> 16) & 0xffff, _signed_dword(wp), 0])
                if msg == 0x2a2:
                    call(window, "onNcMouseLeave", [])
                if msg in (0xa1, 0xa2, 0xa4, 0xa5, 0xa7, 0xa8):
                    name = "onNcMouseDown" if msg in (0xa1, 0xa4, 0xa7) else "onNcMouseUp"
                    call(window, name, [lp & 0xffff, (lp >> 16) & 0xffff,
                                        (msg - 0xa1) // 3, _signed_dword(wp)])
                if msg == 0x120 and to_int(call(window, "onAccelKeyMenu", [wp & 0xffff, (wp >> 16) & 0xffff])):
                    result = default_window_message(hwnd(window), msg, wp, lp)
                    return result if (result >> 16) & 0xffff else result | 0x10000
                if msg == 0x117 and (lp >> 16) & 0xffff and hwnd(window) in system_menus:
                    # Refresh dynamic state when the system menu opens.
                    update_system_menu(window, reset=False)
                if msg in (0x0214, 0x0216):  # WM_SIZING, WM_MOVING
                    if flags["resize" if msg == 0x214 else "move"]:
                        return 1 if with_window_message_rect(lp, lambda ignored: bounds(window)) else None
                    name = "onResizing" if msg == 0x214 else "onMoving"
                    if name not in flags["events"]:
                        return

                    def visit(bounds):
                        rect = _rect(bounds, **({"type": wp} if msg == 0x214 and wp else {}))
                        if to_int(call(window, name, [rect])):
                            x, y, w, h = (to_int(rect.get(k)) for k in ("x", "y", "w", "h"))
                            return x, y, w, h

                    with_window_message_rect(lp, visit)
                    return
                if msg == 0x0112 and wp & 0xfff0 == 0xf030:  # SC_MAXIMIZE
                    if to_int(call(window, "onMaximizeQuery", [])):
                        return 0
                if msg == 0x0005:  # WM_SIZE
                    name = {1: "onMinimize", 2: "onMaximize"}.get(wp)
                    if name:
                        call(window, name, [])
                if msg == 0x0018 and lp in (1, 3):  # owner window opened or closed
                    call(window, "onShow" if lp == 3 else "onHide", [])
                if msg == 0x0006 and to_int(call(window, "onActivateChanged",
                                               [wp & 0xffff, (wp >> 16) & 0xffff])):
                    return 0
                if msg == 0x0312:
                    shift = sum(target for source, target in ((1, 2), (2, 4), (4, 1), (8, 0x100)) if lp & source)
                    if to_int(call(window, "onHotKeyPressed", [_signed_dword(wp), shift])):
                        return 0
                if msg == 0x219 and hwnd(window) in device_notifications:
                    from ..tjs.window_host import is_interface_notification

                    if wp in (0x8000, 0x8004) and is_interface_notification(lp):
                        call(window, "onDeviceChanged", [int(wp == 0x8000)])
                        return 0
                event = {
                    0x0003: ("onMove", [lp & 0xffff, (lp >> 16) & 0xffff]),
                    0x0013: ("onShow", []),
                    0x007e: ("onDisplayChanged", []),
                    0x0211: ("onEnterMenuLoop", []),
                    0x0212: ("onExitMenuLoop", []),
                    0x0231: ("onMoveSizeBegin", []),
                    0x0232: ("onMoveSizeEnd", []),
                    0x02e0: ("onDPIChanged", [wp & 0xffff, (wp >> 16) & 0xffff]),
                }.get(msg)
                if event and (msg != 3 or "onMove" in flags["events"]):
                    call(window, *event)
            finally:
                busy.remove(msg)

        for previous in tuple(attached):
            context.detach_window_message_receiver(previous, token)
            attached.pop(previous)
        tjs.call_class_method("Window", "registerMessageReceiver", window, [0, token, 0])
        attached[window] = receive

    def dispatch(msg, wp, lp, userdata):
        receive = next(iter(attached.values()), None)
        if receive is not None:
            return receive(msg, wp, lp, userdata)

    token = context.window_message_receiver(dispatch)

    def register(this, args):
        if not tjs.is_instance(this, "Window"):
            raise TjsRuntimeError("Window.registerExEvent requires a Window instance")
        state(this)["events"] = {name for name in ("onMoving", "onResizing", "onMove", "onNcMouseMove")
                                 if hasattr(tjs.get_member(this, name, missing=None), "call")}
        state(this)["registered"] = True
        add_receiver(this)

    def cleanup():
        from ..tjs.window_host import (
            clip_window_cursor, dwm_window_attribute, set_iconic_preview, unregister_device_notification,
            window_class_handle, window_dpi_awareness, window_hotkey, window_icon, window_system_menu,
        )

        if cursor_clipped:
            clip_window_cursor(None)
        if original_dpi:
            window_dpi_awareness(original_dpi)
        for (handle, index), (original, installed) in class_changes.items():
            if window_class_handle(handle, index) == installed:
                window_class_handle(handle, index, original)
        class_changes.clear()
        for notification in device_notifications.values():
            unregister_device_notification(notification)
        device_notifications.clear()
        for overlay in overlays.values():
            overlay.close()
        for handle in previews:
            set_iconic_preview(handle, False)
        for handle in forced_previews:
            dwm_window_attribute(handle, 7, 0)
        for handle, identifier in hotkeys:
            window_hotkey(handle, identifier)
        for handle, owned in icons.items():
            window_icon(handle, icons=owned)
        for handle in system_menus:
            window_system_menu(handle)
        icons.clear()
        system_menus.clear()
        overlays.clear()
        previews.clear()
        forced_previews.clear()
        hotkeys.clear()
        for menu, values in tuple(extended_menus.items()):
            if not menu.invalid:
                for key in values:
                    menu.get("_menu_extensions").pop(key, None)
                menu.get("_menu_refresh")(menu)
        for window in attached:
            context.detach_window_message_receiver(window, token)
        attached.clear()

    def bounds(obj, client=False):
        if windows and obj is context.main_window():
            from ..tjs.window_host import window_rect

            get_handle = getattr(storage, "get_window_hwnd", None)
            native = window_rect(get_handle(), client, screen=client) if get_handle else None
            if native is not None:
                return native
        if tjs.is_instance(obj, "WIN32Dialog"):
            rect = tjs.call_class_method("WIN32Dialog", "getClientRect" if client else "getWindowRect", obj, [])
            return tuple(to_int(tjs.get_member(rect, field)) for field in ("x", "y", "w", "h"))
        names = ("innerWidth", "innerHeight") if client and tjs.is_instance(obj, "Window") else ("width", "height")
        pos = (0, 0) if client else tuple(to_int(tjs.get_member(obj, key)) for key in ("left", "top"))
        return (*pos, *(to_int(tjs.get_member(obj, key)) for key in names))

    def monitors():
        read = getattr(storage, "get_display_monitors", None)
        values = list(read() or ()) if read else []
        if not values:
            screen = getattr(storage, "get_screen_size", lambda: (0, 0))()
            size = (0, 0, *screen)
            values = [("", True, size, size)]
        return values

    def description(entry, intersect=None):
        name, primary, monitor, work = entry
        result = _record(name=name, primary=int(primary), monitor=_rect(monitor), work=_rect(work))
        if intersect is not None:
            result.set("intersect", _rect(intersect))
        return result

    def get_monitor(this, args):
        entries = monitors()
        primary = next((entry for entry in entries if entry[1]), entries[0])
        if not args:
            return description(primary)
        if len(args) < 2:
            raise TjsRuntimeError("System.getMonitorInfo requires a Window when nearest is supplied")
        target = args[1]
        if target is None:
            target = context.main_window()
            if target is None:
                return description(primary)
        if target is NULL:
            raise TjsRuntimeError("System.getMonitorInfo requires a Window or WIN32Dialog")
        if not (tjs.is_instance(target, "Window") or tjs.is_instance(target, "WIN32Dialog")):
            raise TjsRuntimeError("System.getMonitorInfo requires a Window or WIN32Dialog")
        target_rect = bounds(target)
        ranked = [(entry, _overlap(target_rect, entry[2])) for entry in entries]
        best, intersection = max(ranked, key=lambda pair: (pair[1][2] * pair[1][3], pair[0][1]))
        if intersection[2] and intersection[3]:
            return description(best)
        if args and not to_bool(args[0]):
            return None
        return description(min(entries, key=lambda entry: (_distance(target_rect, entry[2]), not entry[1])))

    def normal_rect(this, args):
        from ..tjs.window_host import window_placement

        placement = window_placement(hwnd(this))
        if placement:
            x, y, r, b = (placement["normal" + key] for key in ("Left", "Top", "Right", "Bottom"))
            if not args or not to_int(args[0]):
                monitor = get_monitor(None, [1, this])
                ox = to_int(monitor.get("work").get("x")) - to_int(monitor.get("monitor").get("x"))
                oy = to_int(monitor.get("work").get("y")) - to_int(monitor.get("monitor").get("y"))
                x, y, r, b = x + ox, y + oy, r + ox, b + oy
            return _rect((x, y, r - x, b - y))
        return _rect(bounds(this))

    def set_client_rect(this, args):
        from ..tjs.window_host import window_frame_size

        dimensions = _require(args, 1, "Window.setClientRect")[0]
        if not isinstance(dimensions, TjsObject) or dimensions is NULL:
            raise TjsRuntimeError("Window.setClientRect requires a rectangle")
        _, _, width, height = bounds(this, client=True)
        new_width, new_height = (to_int(tjs.get_member(dimensions, name, missing=value))
                                 for name, value in (("w", width), ("h", height)))
        handle = hwnd(this)
        if handle:
            _, _, outer_width, outer_height = bounds(this)
            return int(window_frame_size(handle, new_width + outer_width - width,
                                         new_height + outer_height - height))
        tjs.call_class_method("Window", "setInnerSize", this, [new_width, new_height])
        return 1

    def caption_box(this, args, key, flag):
        from ..tjs.window_host import window_style_flag

        handle = hwnd(this)
        enabled = bool(to_int(args[0])) if args else None
        if handle:
            return window_style_flag(handle, flag, enabled)
        flags = state(this)
        if args:
            flags[key] = enabled
        return int(flags.get(key, False))

    def corner_preference(this, args):
        from ..tjs.window_host import dwm_window_attribute

        handle = hwnd(this)
        return int(dwm_window_attribute(handle, 33, to_int(args[0]) if args else 0)) if handle else None

    def virtual_key(this, args):
        from ..tjs.window_host import map_virtual_key

        code, mode = map(to_int, _require(args, 2, "System.mapVirtualKey")[:2])
        return map_virtual_key(code, mode) if windows else 0

    def clip_cursor(this, args):
        nonlocal cursor_clipped
        if not windows:
            return
        from ..tjs.window_host import clip_window_cursor

        target = args[0] if args else None
        if target is None:
            if clip_window_cursor(None):
                cursor_clipped = False
            return
        if not isinstance(target, TjsObject) or target is NULL:
            raise TjsRuntimeError("System.setClipCursor requires a Window or rectangle")
        area = bounds(target, client=True) if tjs.is_instance(target, "Window") else tuple(
            to_int(tjs.get_member(target, key, missing=None)) for key in ("x", "y", "w", "h"))
        if area[2] > 0 and area[3] > 0 and clip_window_cursor(area):
            cursor_clipped = True

    def native_handle(value):
        if tjs.is_instance(value, "Window"):
            return hwnd(value)
        if tjs.is_instance(value, "WIN32Dialog"):
            return to_int(tjs.get_member(value, "HWND", missing=None))
        return 0 if isinstance(value, TjsObject) else to_int(value)

    def find_window(this, args):
        if not windows:
            return 0
        from ..tjs.window_host import native_window_find

        title, classname, parent, after = (list(args[:4]) + [None] * 4)[:4]
        return native_window_find(title if isinstance(title, str) else None,
                                  classname if isinstance(classname, str) else None,
                                  native_handle(parent), native_handle(after))

    def load_cursor(this, args):
        resource = _require(args, 1, "System.loadCursor")[0]
        if not windows:
            return 0
        from ..tjs.window_host import native_window_cursor

        return native_window_cursor(resource if isinstance(resource, str) else to_int(resource),
                                    to_int(args[1]) if len(args) > 1 else 0)

    def class_handle(this, args):
        target, key = _require(args, 2, "System.classLongPtr")[:2]
        index = {"CURSOR": -12, "ICON": -14, "ICONSM": -34, "BRBACKGROUND": -10}.get(to_str(key).upper())
        handle = native_handle(target) if windows else 0
        if index is None or not handle:
            return None if index is None else 0
        from ..tjs.window_host import window_class_handle

        value = args[2] if len(args) > 2 else None
        if value is None:
            return window_class_handle(handle, index)
        color = to_str(value).upper()
        value = color if index == -10 and color in ("WHITE", "LTGRAY", "GRAY", "DKGRAY", "BLACK") else to_int(value)
        before = window_class_handle(handle, index, value)
        original = class_changes.get((handle, index), (before, None))[0]
        class_changes[handle, index] = original, window_class_handle(handle, index)
        return before

    def dpi_awareness(this, args):
        nonlocal original_dpi
        mode = to_int(_require(args, 1, "System.setDpiAwareness")[0])
        if not windows:
            return 0
        from ..tjs.window_host import window_dpi_awareness

        previous = window_dpi_awareness(mode)
        if not original_dpi:
            original_dpi = previous
        return previous

    def reset_ime(this, args):
        handle = hwnd(this)
        if not handle:
            return None
        from ..tjs.window_host import reset_window_ime

        return reset_window_ime(handle, not args or args[0] is None or to_bool(args[0]))

    def register_devices(this, args):
        registered_state(this)
        guid = args[0] if args and isinstance(args[0], bytes) else None
        if guid is not None and len(guid) != 16:
            raise TjsRuntimeError("Window.registerDeviceChange requires a 16-byte GUID")
        handle = hwnd(this)
        if not handle:
            return
        from ..tjs.window_host import window_device_notification, unregister_device_notification

        old = device_notifications.pop(handle, None)
        if old:
            unregister_device_notification(old)
        notification = window_device_notification(handle, guid)
        if notification:
            device_notifications[handle] = notification

    def show(this, operation):
        from ..tjs.window_host import show_window

        if hwnd(this):
            show_window(hwnd(this), operation)
        else:
            state(this)["show"] = operation
            tjs.set_member(this, "visible", int(operation != 6))

    def showing(this, minimized):
        from ..tjs.window_host import window_showing

        if hwnd(this):
            return window_showing(hwnd(this), minimized)
        return int(state(this).get("show") == (6 if minimized else 3))

    def option(this, args, key):
        flags = registered_state(this)
        flags[key] = bool(to_int(args[0]))

    def registered_state(this):
        flags = state(this)
        if windows and not flags.get("registered"):
            raise TjsRuntimeError("Window.registerExEvent() must be called first")
        return flags

    def message_hook(this, args):
        hooks = registered_state(this)["hooks"]
        on = bool(to_int(args[0])) if args else False
        if len(args) < 2:
            hooks.clear()
            if on:
                hooks.update(range(0x400))
        else:
            value = args[1]
            msg = _NOTIFICATIONS.get(value, -1) if isinstance(value, str) else to_int(value)
            if not 0 <= msg < 0x400:
                raise TjsRuntimeError("Window.setMessageHook: unknown message")
            if on:
                hooks.add(msg)
            else:
                hooks.discard(msg)
        return int(bool(hooks))

    def register_hotkey(this, args):
        registered_state(this)
        identifier = to_int(_require(args, 1, "Window.registerHotKey")[0])
        if not 0 <= identifier < 0xc000:
            raise TjsRuntimeError("Window.registerHotKey: invalid identifier")
        handle = hwnd(this)
        if not handle:
            return None
        vk = to_int(args[1]) if len(args) > 1 else 0
        shift = to_int(args[2]) if len(args) > 2 else 0
        modifiers = sum(target for source, target in ((2, 1), (4, 2), (1, 4), (0x100, 8)) if shift & source)
        if len(args) > 2 and not shift & 0x80:
            modifiers |= 0x4000
        from ..tjs.window_host import window_hotkey

        key = handle, identifier
        if vk and key in hotkeys:
            if window_hotkey(handle, identifier):
                hotkeys.discard(key)
        result = window_hotkey(handle, identifier, vk, modifiers)
        if result:
            if vk:
                hotkeys.add(key)
            else:
                hotkeys.discard(key)
        return int(result)

    def nc_hit_test(this, args):
        from ..tjs.window_host import window_hit_test

        x, y = map(to_int, _require(args, 2, "Window.ncHitTest")[:2])
        return window_hit_test(hwnd(this), x, y)

    def bring_to(this, args):
        from ..tjs.window_host import window_order

        target = to_str(_require(args, 1, "Window.bringTo")[0]).lower()
        order = {"top": 0, "bottom": 1, "topmost": -1, "notopmost": -2}.get(target)
        if order is None:
            raise TjsRuntimeError("Window.bringTo: invalid window order")
        return window_order(hwnd(this), order)

    def set_icon(this, args):
        from ..tjs.window_host import window_icon

        path = to_str(_require(args, 1, "setWindowIcon")[0])
        handle = hwnd(this if tjs.is_instance(this, "Window") else None)
        if not handle:
            return
        with storage.storage_open(path) as source:
            data = source.read(16 * 1024 * 1024 + 1)
        if len(data) > 16 * 1024 * 1024 or not data.startswith(b"\0\0\x01\0"):
            raise TjsRuntimeError("WindowEx: invalid icon")
        window_icon(handle, icons=icons.pop(handle, None))
        owned = window_icon(handle, data=data)
        if owned is None:
            raise TjsRuntimeError("WindowEx: icon could not be loaded")
        icons[handle] = owned

    def reset_icon(this, args):
        from ..tjs.window_host import window_icon

        handle = hwnd(this)
        window_icon(handle, icons=icons.pop(handle, None))

    def set_menu_entries(this, args):
        flags = registered_state(this)
        source = _require(args, 1, "Window.exSystemMenu")[0]
        if source is not NULL and not isinstance(source, TjsArray):
            raise TjsRuntimeError("Window.exSystemMenu requires an Array")
        flags["system_menu"] = source
        update_system_menu(this)

    def update_system_menu(this, reset=True):
        from ..tjs.window_host import window_system_menu

        handle = hwnd(this)
        if not handle:
            return
        source = state(this).get("system_menu")
        entries, menu_path = {}, set()

        def collect(items):
            if not isinstance(items, TjsArray):
                return []
            if id(items) in menu_path or len(menu_path) >= 32:
                raise TjsRuntimeError("Window.exSystemMenu nesting limit reached")
            menu_path.add(id(items))
            try:
                result = []
                for entry in items.items:
                    if not isinstance(entry, TjsObject) or entry is NULL:
                        continue
                    caption = to_str(tjs.get_member(entry, "caption", missing=""))
                    if not caption:
                        continue
                    fields = {key: to_int(tjs.get_member(entry, key, missing=default))
                              for key, default in (("checked", 0), ("enabled", 1), ("break", 0),
                                                   ("group", 0), ("insertID", -1), ("insertPos", -1))}
                    children = collect(tjs.get_member(entry, "children", missing=None)) if caption != "-" else []
                    command = 0
                    if caption != "-":
                        command = 0xefff - len(entries)
                        if command < 1:
                            raise TjsRuntimeError("Window.exSystemMenu has too many entries")
                        if not children:
                            entries[command] = entry
                    result.append((command, caption, fields, children))
                return result
            finally:
                menu_path.remove(id(items))

        specs = collect(source)
        window_system_menu(handle, specs, refresh=not reset)
        if specs:
            system_menus[handle] = entries
        else:
            system_menus.pop(handle, None)

    def reset_menu(this, args):
        update_system_menu(this)

    def set_overlay(this, args):
        from ..tjs.window_host import WindowOverlay

        image = _require(args, 1, "Window.setOverlayBitmap")[0]
        handle = hwnd(this)
        if image in (None, NULL):
            overlay = overlays.pop(handle, None)
            if overlay:
                overlay.close()
            return
        pixels = context.layer_snapshot(image)
        if handle:
            overlay = overlays.get(handle)
            if overlay is None:
                overlay = overlays[handle] = WindowOverlay(handle)
            overlay.image = pixels
            overlay.x = to_int(args[1]) if len(args) > 1 else 0
            overlay.y = to_int(args[2]) if len(args) > 2 else 0
            try:
                overlay.refresh()
            except Exception:
                overlays.pop(handle).close()
                raise
            add_receiver(this)

    def iconic_preview(this, args):
        from ..tjs.window_host import dwm_window_attribute, set_iconic_preview

        image = _require(args, 1, "System.setIconicPreview")[0]
        handle = hwnd()
        if not handle:
            return 0
        if not tjs.is_instance(image, "Layer"):
            enabled = bool(to_int(image))
            if handle in previews:
                set_iconic_preview(handle, False)
                previews.pop(handle)
            result = dwm_window_attribute(handle, 7, enabled)
            if result and enabled:
                forced_previews.add(handle)
            elif result:
                forced_previews.discard(handle)
            return int(result)
        pixels = context.layer_snapshot(image)
        if pixels is None:
            previews.pop(handle, None)
            return int(set_iconic_preview(handle, False))
        if not set_iconic_preview(handle, True):
            return 0
        previews[handle] = pixels
        add_receiver(context.main_window())
        return 1

    def metrics(this, args):
        from ..tjs.window_host import window_metric

        index = _require(args, 1, "System.getSystemMetrics")[0]
        if not isinstance(index, str) or index.upper() not in _METRICS:
            raise TjsRuntimeError("System.getSystemMetrics requires a metric name")
        index = _METRICS[index.upper()]
        if windows:
            return window_metric(index)
        screen = monitors()
        primary = next((entry for entry in screen if entry[1]), screen[0])
        left, top = min(m[2][0] for m in screen), min(m[2][1] for m in screen)
        w = max(m[2][0] + m[2][2] for m in screen) - left
        h = max(m[2][1] + m[2][3] for m in screen) - top
        return {0: primary[2][2], 1: primary[2][3], 76: left, 77: top, 78: w, 79: h, 80: len(screen)}.get(index, 0)

    def double_click_time(this, args):
        if windows:
            from ..tjs.window_host import window_double_click_time
            return window_double_click_time()
        return 500

    def focus_menu(this, args):
        from ..tjs.menu import activate_menu_shortcut

        key = _require(args, 1, "Window.focusMenuByKey")[0]
        if isinstance(key, str):
            key = ord(key[0].upper()) if len(key) == 1 and len(key.upper()) == 1 else 0
        return int(activate_menu_shortcut(context.interpreter, this, to_int(key),
                                         to_int(args[1]) if len(args) > 1 else 2))

    menu_class = tjs.get_global("MenuItem")
    menu_ex = NativeClass("MenuItemEx")
    menu_ex.bases.append(menu_class)
    menu_ex.methods["MenuItemEx"] = NativeFunction("MenuItemEx", context.callback(
        lambda this, args: tjs.call_class_method(menu_class, "MenuItem", this, args, resolve_name=False)))
    builtin_bitmaps = {name: index for index, name in (
        (1, "System"), (2, "Restore"), (3, "Minimize"), (5, "Close"), (6, "CloseDisabled"),
        (7, "MinimizeDisabled"), (8, "PopupClose"), (9, "PopupRestore"), (10, "PopupMaximize"),
        (11, "PopupMinimize"))}

    def menu_property(this, args, key, setting=False):
        assigned = extended_menus.setdefault(this, {})
        if not setting:
            return assigned.get(key, 0)
        value = args[0]
        native_value = None
        if key.startswith("bmp"):
            if isinstance(value, TjsObject) and value is not NULL:
                native_value = context.layer_snapshot(value)
            elif value not in (None, NULL, 0):
                native_value = to_int(value)
                if native_value not in builtin_bitmaps.values():
                    raise TjsRuntimeError("MenuItem bitmap must be a Layer or a system bitmap constant")
        elif key == "break":
            index = to_int(value)
            native_value = {0: 0, 1: 0x40, 2: 0x20}.get(index, index & 0x60)
        else:
            native_value = to_int(value)
        assigned[key] = value
        this.get("_menu_extensions")[key] = native_value
        this.get("_menu_refresh")(this)

    for name in ("rightJustify", "break", "bmpItem", "bmpChecked", "bmpUnchecked", "insertPos", "insertID"):
        context.property("MenuItem." + name, lambda this, args, name=name: menu_property(this, args, name),
                         lambda this, args, name=name: menu_property(this, args, name, True))
    for name, index in builtin_bitmaps.items():
        context.constant("MenuItem.bi" + name, index)
        menu_ex.members["bi" + name] = index
    context.method("MenuItem.popupEx", lambda this, args: tjs.call_class_method("MenuItem", "popup", this, args))
    context.export("MenuItemEx", menu_ex)

    pad_cls = tjs.get_global("Pad")
    pad_ex = NativeClass("PadEx")
    pad_ex.bases.append(pad_cls)

    def pad_create(this, args):
        tjs.call_class_method("Pad", "Pad", this, [])
        this.set("_pad_close_request", context.callback(lambda obj: to_bool(call(obj, "onClose", []))))
        if args and args[0] not in (None, NULL):
            tjs.set_member(this, "title", to_str(args[0]))

    def pad_close(this, args):
        if not to_bool(call(this, "onClose", [])):
            tjs.set_member(this, "visible", 0)

    def set_object_pos(obj, args, subject):
        x, y = map(to_int, _require(args, 2, subject + ".setPos")[:2])
        tjs.set_member(obj, "left", x)
        tjs.set_member(obj, "top", y)

    pad_ex.methods["PadEx"] = NativeFunction("PadEx", context.callback(pad_create))
    pad_ex.methods["close"] = NativeFunction("close", context.callback(pad_close))
    pad_ex.methods["onClose"] = NativeFunction("onClose", context.callback(lambda this, args: None))
    pad_ex.methods["getRect"] = NativeFunction("getRect", context.callback(lambda this, args: _rect(bounds(this))))
    pad_ex.methods["setPos"] = NativeFunction("setPos", context.callback(
        lambda this, args: set_object_pos(this, args, "PadEx")))
    context.export("PadEx", pad_ex)

    legacy = context.gui.legacy_windows
    console = tjs.get_member(tjs.get_global("Debug"), "console", missing=None)
    if isinstance(console, NativeClass):
        placement = {"flags": 0, "showCmd": 1, "minLeft": 0, "minTop": 0, "maxLeft": 0, "maxTop": 0}
        restored = []

        def console_rect():
            if legacy.console_rect is not None:
                return legacy.console_rect
            w, h = getattr(storage, "get_screen_size", lambda: (640, 480))()
            width, height = max(1, min(625, w)), max(1, min(225, h))
            return max(0, (w - width) // 2), max(0, h - height), width, height

        def console_placement(this, args):
            x, y, w, h = console_rect()
            return _record(**placement, normalLeft=x, normalTop=y, normalRight=x+w, normalBottom=y+h)

        def set_console_placement(this, args):
            config = _require(args, 1, "Debug.console.setPlacement")[0]
            if not isinstance(config, TjsObject) or config is NULL:
                raise TjsRuntimeError("Debug.console.setPlacement requires a Dictionary")
            data = console_placement(this, []).props
            for key in data:
                value = tjs.get_member(config, key, missing=None)
                if value is not None:
                    data[key] = to_int(value)
            for key in placement:
                placement[key] = data[key]
            x, y, r, b = (data["normal" + key] for key in ("Left", "Top", "Right", "Bottom"))
            legacy.set_console_rect((x, y, max(1, r-x), max(1, b-y)))
            legacy.set_debug_visible("console", placement["showCmd"] not in (0, 2, 6, 7, 11))

        def console_pos(this, args):
            x, y = map(to_int, _require(args, 2, "Debug.console.setPos")[:2])
            _, _, w, h = console_rect()
            legacy.set_console_rect((x, y, max(1, to_int(args[2])) if len(args) > 2 else w,
                                     max(1, to_int(args[3])) if len(args) > 3 else h))

        def restore_maximize(this, args):
            if placement["showCmd"] == 3:
                placement["showCmd"] = 1
                legacy.set_console_rect(None)
            else:
                placement["showCmd"] = 3
                w, h = getattr(storage, "get_screen_size", lambda: (640, 480))()
                legacy.set_console_rect((0, 0, max(1, w), max(1, h)))
            legacy.set_debug_visible("console", 1)

        for name, callback in (
            ("getRect", lambda this, args: _rect(console_rect())),
            ("setPos", console_pos), ("getPlacement", console_placement), ("setPlacement", set_console_placement),
            ("restoreMaximize", restore_maximize),
            ("bringAfter", lambda this, args: legacy.set_debug_visible("console", 1)),
        ):
            fn = NativeFunction(name, context.callback(callback))
            restored.append((name, console.static_methods.get(name), fn))
            console.static_methods[name] = fn

        def cleanup_console():
            for name, original, installed in restored:
                if console.static_methods.get(name) is installed:
                    if original is None:
                        console.static_methods.pop(name)
                    else:
                        console.static_methods[name] = original
            legacy.set_console_rect(None)

        context.defer(cleanup_console)

    def cursor(this, args, setting=False):
        from ..tjs.window_host import window_cursor_position

        if setting:
            _require(args, 2, "System.setCursorPos")
            pos = tuple(map(to_int, args[:2]))
            if windows:
                return window_cursor_position(pos)
            setter = getattr(storage, "set_mouse_position", None)
            if setter:
                setter(*pos)
            return None
        pos = window_cursor_position() if windows else getattr(storage, "get_mouse_position", lambda: None)()
        return _record(**dict(zip(("x", "y"), pos or (0, 0))))

    def breathe(this, args):
        nonlocal breathing
        if breathing:
            return
        breathing = True
        try:
            if windows:
                from ..tjs.win32_dialog_host import pump_windows_messages
                pump_windows_messages()
        finally:
            breathing = False

    def set_eval_errors(this, args):
        nonlocal log_eval_errors
        before = log_eval_errors
        log_eval_errors = to_bool(_require(args, 1, "Scripts.setEvalErrorLog")[0])
        return int(before)

    def eval_log(next_call, this, args):
        try:
            return next_call(args)
        except TjsRuntimeError as exc:
            if log_eval_errors:
                context.log("Scripts.eval: " + str(exc))
            raise

    context.method("Window.registerExEvent", register)
    context.method("Window.getWindowRect", lambda this, args: _rect(bounds(this)))
    context.method("Window.getClientRect", lambda this, args: _rect(bounds(this, client=True)))
    context.method("Window.setClientRect", set_client_rect)
    context.method("Window.setWindowCornerPreference", corner_preference)
    context.method("System.getDisplayMonitors", lambda this, args: TjsArray(
        [description(entry, entry[2]) for entry in monitors()]), static=True)
    context.method("System.getMonitorInfo", get_monitor, static=True)
    context.method("Window.getNormalRect", normal_rect)
    for name, operation in (("minimize", 6), ("maximize", 3), ("showRestore", 9)):
        context.method("Window." + name, lambda this, args, operation=operation: show(this, operation))
    for key, minimized in (("minimized", True), ("maximized", False)):
        context.property("Window." + key, lambda this, args, minimized=minimized: showing(this, minimized),
                         lambda this, args, minimized=minimized: show(this, (6 if minimized else 3)
                             if to_int(args[0]) else 9) if bool(to_int(args[0])) != bool(showing(this, minimized)) else None)
    for key, flag in (("minimizeBox", 0x20000), ("maximizeBox", 0x10000)):
        def box(this, args, key=key, flag=flag):
            return caption_box(this, args, key, flag)
        context.property("Window." + key, box, box)
    for name, key in (("disableMove", "move"), ("disableResize", "resize"), ("enableNCMouseEvent", "nonclient")):
        context.property("Window." + name, lambda this, args, key=key: int(state(this)[key]),
                         lambda this, args, key=key: option(this, args, key))
    context.method("Window.setMessageHook", message_hook)
    context.method("Window.registerHotKey", register_hotkey)
    context.method("Window.registerDeviceChange", register_devices)
    context.method("Window.resetImeContext", reset_ime)
    context.method("Window.acquireImeControl", lambda this, args: reset_ime(this, []))
    context.method("Window.ncHitTest", nc_hit_test)
    context.method("Window.getNotificationNum", lambda this, args: _NOTIFICATIONS.get(to_str(
        _require(args, 1, "getNotificationNum")[0]), -1), static=True)
    context.method("Window.getNotificationName", lambda this, args: _NOTIFICATION_NAMES.get(to_int(
        _require(args, 1, "getNotificationName")[0]), ""), static=True)
    context.method("Window.bringTo", bring_to)
    context.method("Window.sendToBack", lambda this, args: bring_to(this, ["bottom"]))
    context.method("Window.setWindowIcon", set_icon)
    context.method("Window.resetWindowIcon", reset_icon)
    context.method("Window.setOverlayBitmap", set_overlay)
    context.property("Window.exSystemMenu", lambda this, args: state(this).get("system_menu"),
                     lambda this, args: set_menu_entries(this, args))
    context.method("Window.resetExSystemMenu", reset_menu)
    context.method("System.setApplicationIcon", set_icon, static=True)
    context.method("System.setIconicPreview", iconic_preview, static=True)
    context.constant("System.metrics", _record(**_METRICS))
    context.method("System.getSystemMetrics", metrics, static=True)
    context.method("System.getDoubleClickTime", double_click_time, static=True)
    context.method("System.mapVirtualKey", virtual_key, static=True)
    context.method("System.setClipCursor", clip_cursor, static=True)
    context.method("System.findWindowEx", find_window, static=True)
    context.method("System.loadCursor", load_cursor, static=True)
    context.method("System.classLongPtr", class_handle, static=True)
    context.method("System.setDpiAwareness", dpi_awareness, static=True)
    context.method("System.getAboutString", lambda this, args: "rpkrkr / Ren'Py", static=True)
    context.method("Window.focusMenuByKey", focus_menu)
    for index, name in enumerate(("Error", "Transparent", "NoWhere", "Client", "Caption", "SysMenu", "Size",
                                  "Menu", "HScroll", "VScroll", "MinButton", "MaxButton", "Left", "Right",
                                  "Top", "TopLeft", "TopRight", "Bottom", "BottomLeft", "BottomRight", "Border"), -2):
        context.constant("Window.ncht" + name, index)
    for name, number in (("GrowBox", 4), ("Reduce", 8), ("Zoom", 9)):
        context.constant("Window.ncht" + name, number)
    context.method("System.getCursorPos", cursor, static=True)
    context.method("System.setCursorPos", lambda this, args: cursor(this, args, True), static=True)
    context.method("System.readEnvValue", lambda this, args: os.environ.get(to_str(
        _require(args, 1, "System.readEnvValue")[0])) if storage.supports_desktop_host() else None, static=True)
    context.method("System.expandEnvString", lambda this, args: re.sub(r"%([^%]+)%",
        lambda m: os.environ.get(m[1], m[0]), to_str(_require(args, 1, "System.expandEnvString")[0]))
        if storage.supports_desktop_host() else to_str(_require(args, 1, "System.expandEnvString")[0]), static=True)
    context.method("System.breathe", breathe, static=True)
    context.method("System.isBreathing", lambda this, args: int(breathing), static=True)
    from ..tjs.window_host import window_cpu_flags
    context.method("System.getCPUType", lambda this, args: window_cpu_flags() if windows else 0, static=True)
    context.method("Scripts.setEvalErrorLog", set_eval_errors, static=True)
    context.intercept("Scripts.eval", eval_log)
    context.defer(cleanup)


PLUGINS = (PythonPlugin("windowEx.dll", install),)
