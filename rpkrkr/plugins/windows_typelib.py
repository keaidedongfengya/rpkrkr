"""Automation type libraries, constants and outgoing event interfaces."""

import ctypes as C
from contextlib import contextmanager
from ctypes import wintypes as W
from threading import get_ident

from .windows_com import (DISPID, E_FAIL, HRESULT, IID_DISPATCH, LCID, PEXCEPTION, PPARAMS, PPVOID,
                          PVARIANT, PVOID, REFIID, ComServer, Guid, add_ref, call, check, owned, query,
                          release, unsupported)


_PROVIDE_CLASS_INFO = Guid.parse("b196b283-bab4-101a-b69c-00aa00341d07")
_PROVIDE_CLASS_INFO_2 = Guid.parse("a6bc3ac0-dbaa-11ce-9de3-00aa004bb851")
_CONNECTION_CONTAINER = Guid.parse("b196b284-bab4-101a-b69c-00aa00341d07")


class _TypeAttr(C.Structure):
    _fields_ = [("guid", Guid), ("lcid", LCID), ("reserved", W.DWORD), ("ctor", DISPID), ("dtor", DISPID),
                ("schema", PVOID), ("instance_size", W.ULONG), ("kind", C.c_int),
                ("functions", W.WORD), ("variables", W.WORD), ("implemented", W.WORD)]


class _ElementDesc(C.Structure):
    _fields_ = [("type_data", PVOID), ("vartype", W.WORD), ("parameter_data", PVOID), ("parameter_flags", W.WORD)]


class _VarDesc(C.Structure):
    _fields_ = [("memid", DISPID), ("schema", PVOID), ("value", PVARIANT), ("element", _ElementDesc),
                ("flags", W.WORD), ("kind", C.c_int)]


def _out(pointer, slot, types=(), values=()):
    out = PVOID()
    hr = call(pointer, slot, HRESULT, (*types, PPVOID), *values, C.byref(out))
    return out.value if hr >= 0 else None


@contextmanager
def _descriptor(info, get_slot, release_slot, desc_type, index=None):
    types, values = ((W.UINT,), (index,)) if index is not None else ((), ())
    pointer = _out(info, get_slot, types, values)
    try:
        yield C.cast(pointer, C.POINTER(desc_type)).contents if pointer else None
    finally:
        if pointer:
            call(info, release_slot, None, (PVOID,), pointer)


def _library(dispatch):
    info = _out(dispatch, 4, (W.UINT, LCID), (0, 0))
    if not info:
        return None
    library, index = PVOID(), W.UINT()
    with owned(info):
        hr = call(info, 18, HRESULT, (PPVOID, C.POINTER(W.UINT)), C.byref(library), C.byref(index))
        return library.value if hr >= 0 else None


def _type_infos(library):
    for index in range(call(library, 3, W.UINT, ())):
        info = _out(library, 4, (W.UINT,), (index,))
        if info:
            yield info


def _name(automation, info, member):
    name, count = PVOID(), W.UINT()
    hr = call(info, 7, HRESULT, (DISPID, PPVOID, W.UINT, C.POINTER(W.UINT)), member, C.byref(name), 1, C.byref(count))
    try:
        return automation.read_bstr(name.value) if hr >= 0 and count.value else ""
    finally:
        automation.free_bstr(name.value)


def _type_name(automation, info):
    name = PVOID()
    hr = call(info, 12, HRESULT, (DISPID, PPVOID, PPVOID, C.POINTER(W.DWORD), PPVOID), -1, C.byref(name), None, None, None)
    try:
        return automation.read_bstr(name.value) if hr >= 0 else ""
    finally:
        automation.free_bstr(name.value)


def load_constants(automation, dispatch, target):
    with owned(_library(dispatch)) as library:
        if not library:
            return
        for info in _type_infos(library):
            with owned(info), _descriptor(info, 3, 19, _TypeAttr) as attrs:
                if attrs is None:
                    continue
                for index in range(attrs.variables):
                    with _descriptor(info, 6, 21, _VarDesc, index) as var:
                        if var is not None and var.kind == 2 and not var.flags & (0x40 | 0x80 | 0x400) and var.value:
                            name = _name(automation, info, var.memid)
                            if name:
                                automation.tjs.set_member(target, name, automation.read(var.value.contents),
                                                          ignore_property=True)


def _source_info(dispatch):
    with owned(query(dispatch, _PROVIDE_CLASS_INFO_2)) as provider:
        if provider:
            guid = Guid()
            hr = call(provider, 4, HRESULT, (W.DWORD, REFIID), 1, C.byref(guid))
            if hr >= 0:
                with owned(_library(dispatch)) as library:
                    if library:
                        info = _out(library, 6, (REFIID,), (C.byref(guid),))
                        if info:
                            return info
    with owned(query(dispatch, _PROVIDE_CLASS_INFO)) as provider:
        if not provider:
            return None
        with owned(_out(provider, 3)) as info:
            if info:
                with _descriptor(info, 3, 19, _TypeAttr) as attrs:
                    for index in range(attrs.implemented if attrs is not None else 0):
                        flags, ref = C.c_int(), W.DWORD()
                        hr = call(info, 9, HRESULT, (W.UINT, C.POINTER(C.c_int)), index, C.byref(flags))
                        if hr >= 0 and flags.value & 3 == 3:
                            hr = call(info, 8, HRESULT, (W.UINT, C.POINTER(W.DWORD)), index, C.byref(ref))
                            if hr >= 0:
                                return _out(info, 14, (W.DWORD,), (ref,))
    return None


def _named_source(automation, dispatch, name):
    try:
        guid = Guid.parse(name)
    except ValueError:
        guid = None
    with owned(_library(dispatch)) as library:
        if not library:
            return None
        if guid is not None:
            return _out(library, 6, (REFIID,), (C.byref(guid),))
        for info in _type_infos(library):
            if _type_name(automation, info) == name:
                return info
            release(info)
    return None


class _EventSink(ComServer):
    def __init__(self, automation, source, iid, target):
        self.automation, self.source, self.target = automation, source, target
        add_ref(source)
        super().__init__((IID_DISPATCH, iid), (
            (HRESULT, (C.POINTER(W.UINT),), unsupported),
            (HRESULT, (W.UINT, LCID, PPVOID), unsupported),
            (HRESULT, (REFIID, C.POINTER(W.LPWSTR), W.UINT, LCID, C.POINTER(DISPID)), unsupported),
            (HRESULT, (DISPID, REFIID, LCID, W.WORD, PPARAMS, PVARIANT, PEXCEPTION, C.POINTER(W.UINT)), self._notify),
        ), automation.log)

    def on_release(self):
        release(self.source)

    def _notify(self, member, iid, lcid, flags, params, result, info, argument_error):
        if get_ident() != self.thread:
            return E_FAIL
        name = _name(self.automation, self.source, member)
        tjs = self.automation.tjs
        callback = tjs.get_member(self.target, name)
        if name and hasattr(callback, "call"):
            args = self.automation.arguments(params.contents if params else None)
            value = tjs.call_function(callback, self.target, args)
            if result:
                self.automation.write(result.contents, value)
        return 0


class EventConnection:
    def __init__(self, point, cookie):
        self.point, self.cookie = point, cookie
        add_ref(point)

    def close(self):
        point, self.point = self.point, None
        if point:
            with owned(point):
                call(point, 6, HRESULT, (W.DWORD,), self.cookie)


def connect_event(automation, dispatch, name, target):
    info = _named_source(automation, dispatch, name) if name else _source_info(dispatch)
    with owned(info), owned(query(dispatch, _CONNECTION_CONTAINER)) as container:
        if not info or not container:
            return None
        with _descriptor(info, 3, 19, _TypeAttr) as attrs:
            if attrs is None:
                return None
            iid = Guid.from_buffer_copy(attrs.guid)
        with owned(_out(container, 4, (REFIID,), (C.byref(iid),))) as point:
            if not point:
                return None
            sink = _EventSink(automation, info, iid, target)
            try:
                cookie = W.DWORD()
                check(call(point, 5, HRESULT, (PVOID, C.POINTER(W.DWORD)), sink.pointer, C.byref(cookie)),
                      "Subscribe to COM event " + name)
                return EventConnection(point, cookie.value)
            finally:
                sink.release()
