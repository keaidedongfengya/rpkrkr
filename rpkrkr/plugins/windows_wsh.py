"""In-process Active Scripting for KiriKiri's wsh.dll."""

import ctypes as C
from ctypes import wintypes as W

from ..tjs.window_host import _bind
from .legacy_parsers import require
from .tjs import TjsRuntimeError, decode_tjs, read_storage, to_str
from .windows_com import (HRESULT, LCID, PEXCEPTION, PPVOID, PVARIANT, PVOID, Apartment, Automation, ComError,
                          ComServer, ExceptionInfo, Guid, TjsDispatch, Variant, call, check, query, release, success)
from .windows_ole import OleBindings


_SITE = Guid.parse("db01a1e3-a42b-11cf-8f20-00805f2cd064")
_ENGINE = Guid.parse("bb1a2ae1-a4f9-11cf-8f20-00805f2cd064")
_PARSER = Guid.parse("c7ef7658-e1ee-480e-97ea-d52cb4d76d17" if C.sizeof(PVOID) == 8
                     else "bb1a2ae2-a4f9-11cf-8f20-00805f2cd064")
_ITEM = "kirikiri"


class _ScriptSite(ComServer):
    def __init__(self, automation, bridge):
        self.automation = automation
        self.bridge = bridge
        self.last_error = ""
        self.lcid = _bind(C.WinDLL("kernel32"), "GetUserDefaultLCID", LCID)
        super().__init__((_SITE,), (
            (HRESULT, (C.POINTER(LCID),), self._get_lcid),
            (HRESULT, (W.LPCWSTR, W.DWORD, PPVOID, PPVOID), self._get_item),
            (HRESULT, (PPVOID,), self._version),
            (HRESULT, (PVARIANT, PEXCEPTION), success),
            (HRESULT, (C.c_int,), success),
            (HRESULT, (PVOID,), self._on_error),
            (HRESULT, (), success),
            (HRESULT, (), success),
        ), automation.log)

    def _get_lcid(self, output):
        output[0] = self.lcid()
        return 0

    def _get_item(self, name, mask, obj, type_info):
        if obj:
            obj[0] = None
        if type_info:
            type_info[0] = None
        if not name or name.casefold() != _ITEM:
            return -2147319765  # TYPE_E_ELEMENTNOTFOUND
        if obj and mask & 1:  # SCRIPTINFO_IUNKNOWN
            self.bridge.add_ref()
            obj[0] = self.bridge.pointer
        return 0

    def _version(self, output):
        output[0] = self.automation.bstr("1")
        return 0

    def _on_error(self, error):
        info = ExceptionInfo()
        call(error, 3, HRESULT, (PEXCEPTION,), C.byref(info))
        message = self.automation.error_info(info)
        context, line, column = W.DWORD(), W.ULONG(), W.LONG()
        hr = call(error, 4, HRESULT, (C.POINTER(W.DWORD), C.POINTER(W.ULONG), C.POINTER(W.LONG)),
                  C.byref(context), C.byref(line), C.byref(column))
        where = "line %d, column %d" % (line.value + 1, column.value + 1) if hr >= 0 else "script error"
        self.last_error = where + (": " + message if message else "")
        return 0


class _Engine:
    def __init__(self, apartment, automation, bridge, clsid):
        self.automation = automation
        self.engine = apartment.create(clsid, _ENGINE, 1)  # CLSCTX_INPROC_SERVER
        self.parser = None
        self.site = None
        try:
            self.parser = query(self.engine, _PARSER)
            if not self.parser:
                raise TjsRuntimeError("COM class has no Active Scripting parser")
            self.site = _ScriptSite(automation, bridge)
            check(call(self.engine, 3, HRESULT, (PVOID,), self.site.pointer), "Set Active Scripting site")
            check(call(self.parser, 3, HRESULT, ()), "Initialize Active Scripting parser")
            check(call(self.engine, 8, HRESULT, (W.LPCWSTR, W.DWORD), _ITEM, 6), "Register the kirikiri script object")
        except Exception:
            self.close()
            raise

    def execute(self, source, engine_name):
        previous_error = self.site.last_error
        self.site.last_error = ""
        value, info = Variant(), ExceptionInfo()
        try:
            hr = call(self.parser, 5, HRESULT,
                      (W.LPCWSTR, W.LPCWSTR, PVOID, W.LPCWSTR, C.c_size_t, W.ULONG, W.DWORD, PVARIANT, PEXCEPTION),
                      source, _ITEM, None, None, 0, 0, 0, C.byref(value), C.byref(info))
            description = self.automation.error_info(info)
            if hr >= 0:
                hr = call(self.engine, 5, HRESULT, (C.c_int,), 2)  # SCRIPTSTATE_CONNECTED
            if hr < 0 or self.site.last_error:
                raise ComError(hr if hr < 0 else -2147352567, "Execute " + engine_name,
                               self.site.last_error or description)
            return self.automation.read(value)
        finally:
            self.automation.clear(C.byref(value))
            self.site.last_error = previous_error

    def close(self):
        if self.engine:
            call(self.engine, 7, HRESULT, ())  # IActiveScript::Close
            release(self.parser)
            release(self.engine)
            self.engine = self.parser = None
        if self.site is not None:
            self.site.release()
            self.site = None


def install(context):
    tjs, storage = context.tjs, context.storage
    extensions = {"js": "JScript", "vbs": "VBScript", "pl": "PerlScript", "pls": "PerlScript",
                  "rb": "RubyScript", "rbs": "RubyScript"}
    engines = {}
    apartment = bridge = automation = bindings = None
    running = 0
    installed = True

    def execute(source, engine):
        nonlocal apartment, bridge, automation, bindings, running
        if not installed:
            raise TjsRuntimeError("wsh.dll is unloaded")
        name = extensions.get(engine.casefold(), engine)
        if apartment is None:
            apartment = Apartment()
            automation = Automation(tjs, storage.log)
            bindings = OleBindings(automation)
            bridge = TjsDispatch(automation, tjs.global_object)
        clsid = apartment.class_id(name)
        key = bytes(clsid)
        if key not in engines:
            engines[key] = _Engine(apartment, automation, bridge, clsid)
        running += 1
        try:
            return engines[key].execute(source, name)
        finally:
            running -= 1

    def add_progid(this, args):
        require(args, 2, "Scripts.addProgId")
        extensions[to_str(args[0]).casefold()] = to_str(args[1])

    def exec_wsh(this, args):
        require(args, 2, "Scripts.execWSH")
        return execute(to_str(args[0]), to_str(args[1]))

    def exec_storage(this, args):
        require(args, 1, "Scripts.execStorageWSH")
        name = to_str(args[0])
        engine = to_str(args[1]) if len(args) > 1 else name.rpartition(".")[2]
        if not engine:
            raise TjsRuntimeError("Cannot determine a script engine for " + name)
        try:
            source = decode_tjs(read_storage(storage, name), storage.text_encoding)
        except (OSError, KeyError, ValueError) as error:
            raise TjsRuntimeError("Cannot read Active Scripting storage " + name) from error
        return execute(source, engine)

    def uninstall():
        nonlocal apartment, bridge, automation, bindings, installed
        if running or (bindings is not None and bindings.depth):
            return False
        installed = False
        for engine in engines.values():
            engine.close()
        engines.clear()
        if apartment is not None:
            if bridge is not None:
                bridge.release()
            if bindings is not None:
                bindings.close()
            apartment.close()
            apartment = bridge = automation = bindings = None
        return True

    context.method("Scripts.addProgId", add_progid)
    context.method("Scripts.execWSH", exec_wsh)
    context.method("Scripts.execStorageWSH", exec_storage)
    return uninstall
