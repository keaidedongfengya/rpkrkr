"""Win32 message transport used by the KiriKiri messenger plugin."""

import ctypes as C
import os
import sys
from ctypes import wintypes as W
from dataclasses import dataclass, field
from weakref import WeakKeyDictionary

from ..tjs.window_host import WINDOW_ATTACH, WINDOW_DETACH, _bind
from .legacy_parsers import require
from .tjs import TjsRuntimeError, to_bool, to_int, to_str


_WM_COPYDATA = 0x004a
_WINDOW_MARKER = "rpkrkr.messenger"


class _CopyData(C.Structure):
    _fields_ = [("atom", C.c_size_t), ("size", W.DWORD), ("data", C.c_void_p)]


class _MessageHost:
    def __init__(self):
        user, kernel = C.windll.user32, C.windll.kernel32
        self.register_message = _bind(user, "RegisterWindowMessageW", W.UINT, W.LPCWSTR)
        self.mark = _bind(user, "SetPropW", W.BOOL, W.HWND, W.LPCWSTR, W.HANDLE)
        self.unmark = _bind(user, "RemovePropW", W.HANDLE, W.HWND, W.LPCWSTR)
        self.get_property = _bind(user, "GetPropW", W.HANDLE, W.HWND, W.LPCWSTR)
        self.class_name = _bind(user, "GetClassNameW", C.c_int, W.HWND, W.LPWSTR, C.c_int)
        self.enum_proc = C.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)
        self.enum_windows = _bind(user, "EnumWindows", W.BOOL, self.enum_proc, W.LPARAM)
        self.send = _bind(user, "SendMessageTimeoutW", C.c_ssize_t, W.HWND, W.UINT, W.WPARAM,
                          W.LPARAM, W.UINT, W.UINT, C.POINTER(C.c_size_t))
        self.add_atom = _bind(kernel, "GlobalAddAtomW", W.ATOM, W.LPCWSTR)
        self.delete_atom = _bind(kernel, "GlobalDeleteAtom", W.ATOM, W.ATOM)
        self.get_atom_name = _bind(kernel, "GlobalGetAtomNameW", W.UINT, W.ATOM, W.LPWSTR, C.c_int)

    def message_id(self, value):
        if isinstance(value, str):
            return self.register_message(value)
        return to_int(value) & 0xffffffff

    def broadcast(self, sender, message, wparam, lparam):
        targets = []
        name = C.create_unicode_buffer(256)

        @self.enum_proc
        def collect(hwnd, _):
            if hwnd != sender and (self.get_property(hwnd, _WINDOW_MARKER)
                                   or self.class_name(hwnd, name, len(name)) and name.value == "TTVPWindowForm"):
                targets.append(hwnd)
            return True

        self.enum_windows(collect, 0)
        for hwnd in targets:
            self.send(hwnd, message, wparam, lparam, 2, 1000, None)  # SMTO_ABORTIFHUNG

    def receive_copydata(self, address):
        if not address:
            return None
        data = C.cast(address, C.POINTER(_CopyData)).contents
        if not data.data or data.size < 2 or data.size & 1:
            return None
        name = C.create_unicode_buffer(256)
        key = name.value if self.get_atom_name(data.atom & 0xffff, name, len(name)) else None
        message = C.string_at(data.data, data.size).decode("utf-16-le", "surrogatepass").split("\0", 1)[0]
        return key, message


@dataclass
class _WindowState:
    enabled: bool = False
    key: str = ""
    receivers: dict = field(default_factory=dict)


def install(context):
    host = _MessageHost()
    tjs, storage = context.tjs, context.storage
    states = WeakKeyDictionary()
    atoms = {}
    hwnd = 0
    receiver_window = None

    def state(window):
        if window not in states:
            states[window] = _WindowState()
        return states[window]

    def save_handle(window, handle):
        key = state(window).key
        if not handle or not key:
            return
        directory = storage.get_personal_path()
        if not directory:
            raise TjsRuntimeError("The messenger HWND file requires a user data directory")
        name = os.path.join(directory, os.path.basename(sys.executable) + "." + key)
        try:
            os.makedirs(directory, exist_ok=True)
            with open(name, "wb") as stream:
                stream.write(str(handle).encode("ascii"))
        except (OSError, ValueError) as error:
            raise TjsRuntimeError("Cannot write the messenger HWND file: " + name) from error

    def detach():
        nonlocal hwnd
        if hwnd:
            host.unmark(hwnd, _WINDOW_MARKER)
            hwnd = 0

    def attach(window):
        nonlocal hwnd
        current = tjs.get_member(window, "HWND")
        if current and current != hwnd:
            detach()
            if not host.mark(current, _WINDOW_MARKER, 1):
                raise TjsRuntimeError("Cannot register the messenger window")
            hwnd = current
            save_handle(window, hwnd)

    def receive(message, wparam, lparam, userdata):
        window = receiver_window
        if window is None:
            return None
        if message == WINDOW_DETACH:
            detach()
            return None
        if message == WINDOW_ATTACH:
            attach(window)
            return None
        if message == _WM_COPYDATA:
            payload = host.receive_copydata(lparam)
            if payload is None:
                return None
            callback = tjs.get_member(window, "onMessageReceived")
            if callback is not None:
                tjs.call_function(callback, window, list(payload))
            return 1
        receiver = state(window).receivers.get(message)
        if receiver is None:
            return None
        handler, data = receiver
        if isinstance(handler, int):
            result = context.dispatch_window_message_receiver(handler, message, wparam, lparam, data)
        else:
            if isinstance(handler, str):
                handler = tjs.get_member(window, handler)
            result = tjs.call_function(handler, window, [data, C.c_int32(wparam).value, C.c_int32(lparam).value])
        return 1 if to_int(result) else None

    token = context.window_message_receiver(receive)

    def disable():
        nonlocal receiver_window
        detach()
        if receiver_window is not None:
            context.detach_window_message_receiver(receiver_window, token)
            receiver_window = None

    def enable(this, args):
        nonlocal receiver_window
        value = to_bool(args[0])
        target = state(this)
        if target.enabled == value:
            return
        if this is context.main_window():
            disable()
            if value:
                receiver_window = this
                try:
                    attach(this)
                    tjs.call_function(tjs.get_member(this, "registerMessageReceiver"), this, [0, token, 0])
                except Exception:
                    disable()
                    raise
        target.enabled = value

    def set_key(this, args):
        key = to_str(args[0])
        if any(char in key for char in '\\/:*?"<>|\0'):
            raise TjsRuntimeError("Invalid messenger HWND filename key")
        target = state(this)
        if key != target.key:
            target.key = key
            if target.enabled and this is receiver_window:
                save_handle(this, hwnd)

    def register(this, args):
        require(args, 2, "Window.registerUserMessageReceiver")
        mode = to_int(args[0])
        message = host.message_id(args[1])
        receivers = state(this).receivers
        if mode == 0:
            require(args, 4, "Window.registerUserMessageReceiver")
            receivers[message] = (args[2], args[3])
        elif mode == 1:
            receivers.pop(message, None)
        return C.c_int32(message).value

    def send_user(this, args):
        require(args, 3, "Window.sendUserMessage")
        sender = tjs.get_member(this, "HWND")
        wparam, lparam = (C.c_int32(to_int(value)).value for value in args[1:3])
        host.broadcast(sender, host.message_id(args[0]), wparam, lparam)

    def send_text(this, args):
        require(args, 2, "Window.sendMessage")
        key, message = (to_str(value).split("\0", 1)[0] for value in args[:2])
        sender = tjs.get_member(this, "HWND")
        atom = atoms.get(key, 0)
        if not atom:
            atom = host.add_atom(key)
            if atom:
                atoms[key] = atom
        raw = (message + "\0").encode("utf-16-le", "surrogatepass")
        buffer = C.create_string_buffer(raw)
        payload = _CopyData(atom, len(raw), C.addressof(buffer))
        host.broadcast(sender, _WM_COPYDATA, sender, C.addressof(payload))

    def uninstall():
        disable()
        for atom in atoms.values():
            host.delete_atom(atom)
        atoms.clear()
        states.clear()

    context.property("Window.messageEnable", lambda this, args: int(state(this).enabled), enable)
    context.property("Window.storeHWND", lambda this, args: state(this).key, set_key)
    context.method("Window.registerUserMessageReceiver", register)
    context.method("Window.sendUserMessage", send_user)
    context.method("Window.sendMessage", send_text)
    return uninstall
