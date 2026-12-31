"""Host Windows ActiveX controls in a child or independent Win32 window."""

import ctypes as C
from ctypes import wintypes as W
from weakref import WeakSet, ref

from ..tjs.window_host import WINDOW_ATTACH, WINDOW_DETACH, _bind
from .legacy_parsers import require
from .tjs import NULL, NativeClass, NativeFunction, TjsObject, TjsRuntimeError, to_bool, to_int, to_str
from .windows_com import (DISPID, HRESULT, IID_DISPATCH, IID_DISPATCH_EX, IID_NULL, LCID, PEXCEPTION, PPARAMS,
                          PPVOID, PVARIANT, PVOID, REFIID, ComServer, Guid, TjsDispatch, call, check, owned,
                          query, release, unsupported)
from .windows_ole import OleState


_AX_HOST = Guid.parse("b6ea2050-048a-11d1-82b9-00c04fb9942e")
_UI_HANDLER = Guid.parse("425b5af0-65f1-11d1-9611-0000f81e0d0d")


class _ExternalUI(ComServer):
    def __init__(self, automation):
        self.bridge = TjsDispatch(automation, automation.tjs.global_object)
        super().__init__((_UI_HANDLER,), (
            (HRESULT, (C.POINTER(W.UINT),), unsupported),
            (HRESULT, (W.UINT, LCID, PPVOID), unsupported),
            (HRESULT, (REFIID, C.POINTER(W.LPWSTR), W.UINT, LCID, C.POINTER(DISPID)), unsupported),
            (HRESULT, (DISPID, REFIID, LCID, W.WORD, PPARAMS, PVARIANT, PEXCEPTION, C.POINTER(W.UINT)), unsupported),
            (HRESULT, (W.DWORD, W.DWORD, W.DWORD, PVOID, PVOID, C.POINTER(HRESULT)), self._context_menu),
            (HRESULT, (C.POINTER(W.DWORD), C.POINTER(W.DWORD)), unsupported),
            (HRESULT, (W.DWORD, PVOID, PVOID, PVOID, PVOID, C.POINTER(HRESULT)), unsupported),
            (HRESULT, (), unsupported),
            (HRESULT, (), unsupported),
            (HRESULT, (C.c_short,), unsupported),
            (HRESULT, (C.c_short,), unsupported),
            (HRESULT, (C.c_short,), unsupported),
            (HRESULT, (W.LONG, W.LONG, W.LONG, W.LONG, PVOID, C.c_short), unsupported),
            (HRESULT, (W.DWORD, W.DWORD, W.DWORD, W.DWORD, PVOID, W.DWORD, C.POINTER(HRESULT)), unsupported),
            (HRESULT, (PPVOID, W.DWORD), unsupported),
            (HRESULT, (PVOID, PPVOID), unsupported),
            (HRESULT, (PPVOID,), self._external),
            (HRESULT, (W.DWORD, PVOID, PPVOID), unsupported),
            (HRESULT, (PVOID, PPVOID), unsupported),
        ), automation.log)

    def _query(self, iid, result):
        if iid and bytes(iid.contents) in (bytes(IID_DISPATCH), bytes(IID_DISPATCH_EX)):
            return self.bridge._query(iid, result)
        return super()._query(iid, result)

    def _context_menu(self, display_id, x, y, command, dispatch, result):
        result[0] = 0
        return 0

    def _external(self, result):
        self.bridge.add_ref()
        result[0] = self.bridge.pointer
        return 0

    def on_release(self):
        self.bridge.release()


class _ActiveXWindows:
    def __init__(self):
        user, atl = C.WinDLL("user32"), C.WinDLL("atl")
        if not _bind(atl, "AtlAxWinInit", W.BOOL)():
            raise TjsRuntimeError("Cannot initialize the Windows ActiveX host")
        self.create = _bind(user, "CreateWindowExW", W.HWND, W.DWORD, W.LPCWSTR, W.LPCWSTR, W.DWORD,
                            C.c_int, C.c_int, C.c_int, C.c_int, W.HWND, W.HMENU, W.HINSTANCE, PVOID)
        self.destroy = _bind(user, "DestroyWindow", W.BOOL, W.HWND)
        self.is_window = _bind(user, "IsWindow", W.BOOL, W.HWND)
        self.show = _bind(user, "ShowWindow", W.BOOL, W.HWND, C.c_int)
        self.is_visible = _bind(user, "IsWindowVisible", W.BOOL, W.HWND)
        self.move = _bind(user, "MoveWindow", W.BOOL, W.HWND, C.c_int, C.c_int, C.c_int, C.c_int, W.BOOL)
        self.client_rect = _bind(user, "GetClientRect", W.BOOL, W.HWND, C.POINTER(W.RECT))
        self.create_control = _bind(atl, "AtlAxCreateControlEx", HRESULT, W.LPCWSTR, W.HWND, PVOID,
                                    PPVOID, PPVOID, REFIID, PVOID)


class _ActiveHost(OleState):
    def __init__(self, windows, bindings, owner, window, progid, geometry):
        super().__init__()
        self.windows, self.bindings, self.progid = windows, bindings, progid
        self.owner = ref(owner)
        self.parent = ref(window) if window is not None else None
        self.geometry = list(geometry)
        self.hwnd = self.parent_hwnd = self.host = None
        self.external_ui = False
        self.disposed = False

    def bounds(self):
        left, top, width, height = self.geometry
        if self.parent_hwnd and (width == -1 or height == -1):
            rect = W.RECT()
            if self.windows.client_rect(self.parent_hwnd, C.byref(rect)):
                return rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top
        return left, top, max(0, width), max(0, height)

    def attach(self, parent):
        if self.hwnd and self.windows.is_window(self.hwnd) and self.parent_hwnd == parent:
            return
        self.close()
        self.parent_hwnd = parent
        style = 0x42000000 if parent else 0x02cf0000  # WS_CHILD or WS_OVERLAPPEDWINDOW, plus WS_CLIPCHILDREN.
        self.hwnd = self.windows.create(0, "STATIC", "", style, *self.bounds(), parent, None, None, None)
        if not self.hwnd:
            return
        host, control = PVOID(), PVOID()
        try:
            check(self.windows.create_control(self.progid, self.hwnd, None, C.byref(host), C.byref(control),
                                              C.byref(IID_NULL), None), "Create ActiveX control " + self.progid)
            self.host = query(host.value, _AX_HOST)
            self.pointer = query(control.value, IID_DISPATCH)
            owner = self.owner()
            if self.host and owner is not None:
                bridge = TjsDispatch(self.bindings.automation, owner, weak_target=True)
                with owned(bridge.pointer):
                    check(call(self.host, 7, HRESULT, (PVOID,), bridge.pointer), "Set ActiveX external dispatch")
                if self.external_ui:
                    self._install_external_ui()
        finally:
            release(control.value)
            release(host.value)

    def set_external_ui(self):
        if self.external_ui:
            return
        self._install_external_ui()
        self.external_ui = True

    def _install_external_ui(self):
        if self.host:
            handler = _ExternalUI(self.bindings.automation)
            with owned(handler.pointer):
                check(call(self.host, 8, HRESULT, (PVOID,), handler.pointer), "Set ActiveX external UI")

    def close(self):
        super().close()
        hwnd, self.hwnd = self.hwnd, None
        if hwnd and self.windows.is_window(hwnd):
            self.windows.destroy(hwnd)
        host, self.host = self.host, None
        release(host)
        self.parent_hwnd = None

    def dispose(self):
        self.disposed = True
        self.close()

    def update_geometry(self):
        if self.hwnd and self.windows.is_window(self.hwnd):
            self.windows.move(self.hwnd, *self.bounds(), True)


def active_x_class(context, bindings, get_apartment):
    tjs, storage = context.tjs, context.storage
    controls = WeakSet()
    windows = None

    def attach(state, hwnd):
        try:
            state.attach(hwnd)
        except TjsRuntimeError as error:
            storage.log(str(error))

    def receive(message, wparam, lparam, userdata):
        if message not in (WINDOW_ATTACH, WINDOW_DETACH, 0x0005):  # WM_SIZE
            return None
        with bindings.active():
            for state in tuple(controls):
                if state.disposed or state.parent is None or state.parent() is not context.main_window():
                    continue
                if message == WINDOW_DETACH:
                    state.close()
                elif message == WINDOW_ATTACH:
                    hwnd = getattr(storage, "get_window_hwnd", lambda: 0)()
                    if hwnd:
                        attach(state, hwnd)
                elif -1 in state.geometry[2:]:
                    state.update_geometry()
        return None

    token = context.window_message_receiver(receive)
    cls = NativeClass("ActiveX")
    cls.bases.append(bindings.ole)

    def construct(this, args):
        nonlocal windows
        require(args, 1, "ActiveX")
        window = args[1] if len(args) > 1 else None
        if window is NULL:
            window = None
        elif isinstance(window, TjsObject) and "Window" not in tjs.class_instance_names(window):
            raise TjsRuntimeError("ActiveX requires a Window as its second argument")
        elif not isinstance(window, TjsObject):
            window = None
        geometry = list(map(to_int, args[2:6])) if len(args) >= 6 else [0, 0, -1, -1]
        with bindings.active():
            if not get_apartment().sta:
                raise TjsRuntimeError("ActiveX requires an STA thread")
            if windows is None:
                windows = _ActiveXWindows()
            state = _ActiveHost(windows, bindings, this, window, to_str(args[0]), geometry)
            controls.add(state)
            bindings.bind(this, state)
            if window is None:
                attach(state, None)
            else:
                tjs.call_function(tjs.get_member(window, "registerMessageReceiver"), window, [0, token, 0])
                hwnd = tjs.get_member(window, "HWND")
                if hwnd:
                    attach(state, hwnd)

    def state_of(this):
        state = this.get("_ole_state")
        if not isinstance(state, _ActiveHost):
            raise TjsRuntimeError("ActiveX instance expected")
        return state

    def change_geometry(this, args, offset, count):
        require(args, count, "ActiveX geometry")
        state = state_of(this)
        with bindings.active():
            state.geometry[offset:offset + count] = map(to_int, args[:count])
            state.update_geometry()

    def set_visible(this, args):
        state = state_of(this)
        if state.hwnd and state.windows.is_window(state.hwnd):
            enabled = to_bool(args[0])
            with bindings.active():
                if enabled:
                    state.update_geometry()
                state.windows.show(state.hwnd, 1 if enabled else 0)

    def set_external_ui(this, args):
        with bindings.active():
            state_of(this).set_external_ui()

    def is_valid_window(this, args):
        state = state_of(this)
        return int(bool(state.hwnd and state.windows.is_window(state.hwnd)))

    def is_visible(this, args):
        state = state_of(this)
        return int(bool(state.hwnd and state.windows.is_visible(state.hwnd)))

    cls.methods.update(ActiveX=NativeFunction("ActiveX", construct),
                       setPos=NativeFunction("setPos", lambda this, args: change_geometry(this, args, 0, 2)),
                       setSize=NativeFunction("setSize", lambda this, args: change_geometry(this, args, 2, 2)),
                       setExternalUI=NativeFunction("setExternalUI", set_external_ui))
    cls.properties["isValidWindow"] = (NativeFunction("(getter)", is_valid_window), None)
    cls.properties["visible"] = (NativeFunction("(getter)", is_visible),
                                 NativeFunction("(setter)", set_visible))
    for index, name in enumerate(("left", "top", "width", "height")):
        cls.properties[name] = (NativeFunction("(getter)", lambda this, args, i=index: state_of(this).geometry[i]),
                                NativeFunction("(setter)", lambda this, args, i=index: change_geometry(this, args, i, 1)))
    return cls
