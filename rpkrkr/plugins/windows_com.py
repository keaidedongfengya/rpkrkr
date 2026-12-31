"""COM Automation ABI shared by the Windows-only TJS plugins."""

import ctypes as C
from contextlib import contextmanager
from ctypes import wintypes as W
from threading import get_ident
from uuid import UUID
from weakref import ref

from ..tjs.window_host import _bind
from .tjs import NULL, TjsArray, TjsRuntimeError


HRESULT = C.c_long
PVOID = C.c_void_p
PPVOID = C.POINTER(PVOID)
DISPID = C.c_long
LCID = W.DWORD
METHOD, GET, PUT, PUTREF = 1, 2, 4, 8
E_NOTIMPL = -2147467263
E_NOINTERFACE = -2147467262
E_POINTER = -2147467261
E_FAIL = -2147467259
DISP_E_MEMBERNOTFOUND = -2147352573
DISP_E_UNKNOWNNAME = -2147352570
DISP_E_EXCEPTION = -2147352567
DISP_E_BADPARAMCOUNT = -2147352562
DISP_E_PARAMNOTOPTIONAL = -2147352561


class Guid(C.Structure):
    _fields_ = [("data1", C.c_uint32), ("data2", C.c_uint16), ("data3", C.c_uint16), ("data4", C.c_ubyte * 8)]

    @classmethod
    def parse(cls, text):
        return cls.from_buffer_copy(UUID(text).bytes_le)


REFIID = C.POINTER(Guid)
IID_NULL = Guid()
IID_UNKNOWN = Guid.parse("00000000-0000-0000-c000-000000000046")
IID_DISPATCH = Guid.parse("00020400-0000-0000-c000-000000000046")
IID_DISPATCH_EX = Guid.parse("a6ef9860-c720-11d0-9337-00a0c90dcaa9")


class _Record(C.Structure):
    _fields_ = [("data", PVOID), ("info", PVOID)]


class _VariantValue(C.Union):
    _fields_ = [("i1", C.c_int8), ("ui1", C.c_uint8), ("i2", C.c_int16), ("ui2", C.c_uint16),
                ("i4", C.c_int32), ("ui4", C.c_uint32), ("i8", C.c_int64), ("ui8", C.c_uint64),
                ("r4", C.c_float), ("r8", C.c_double), ("pointer", PVOID), ("record", _Record)]


class Variant(C.Structure):
    _anonymous_ = ("value",)
    _fields_ = [("vt", W.USHORT), ("reserved", W.USHORT * 3), ("value", _VariantValue)]


class DispatchParams(C.Structure):
    _fields_ = [("args", C.POINTER(Variant)), ("named", C.POINTER(DISPID)),
                ("count", W.UINT), ("named_count", W.UINT)]


class ExceptionInfo(C.Structure):
    _fields_ = [("code", W.WORD), ("reserved", W.WORD), ("source", PVOID), ("description", PVOID),
                ("help_file", PVOID), ("help_context", W.DWORD), ("reserved_ptr", PVOID),
                ("deferred_fill", PVOID), ("scode", HRESULT)]


PVARIANT = C.POINTER(Variant)
PPARAMS = C.POINTER(DispatchParams)
PEXCEPTION = C.POINTER(ExceptionInfo)


class ComError(TjsRuntimeError):
    def __init__(self, code, operation, description=""):
        self.code = code
        message = "%s (HRESULT 0x%08X)" % (operation, code & 0xffffffff)
        super().__init__(message + (" — " + description if description else ""))


def check(hr, operation):
    if hr < 0:
        raise ComError(hr, operation)


def call(pointer, slot, result, types, *args):
    vtable = C.cast(pointer, C.POINTER(C.POINTER(PVOID))).contents
    return C.WINFUNCTYPE(result, PVOID, *types)(vtable[slot])(pointer, *args)


def add_ref(pointer):
    if pointer:
        return call(pointer, 1, W.ULONG, ())
    return 0


def release(pointer):
    if pointer:
        return call(pointer, 2, W.ULONG, ())
    return 0


@contextmanager
def owned(pointer):
    try:
        yield pointer
    finally:
        release(pointer)


def query(pointer, iid):
    result = PVOID()
    if pointer:
        call(pointer, 0, HRESULT, (REFIID, PPVOID), C.byref(iid), C.byref(result))
    return result.value


class Apartment:
    def __init__(self):
        ole = C.WinDLL("ole32")
        self._uninitialize = _bind(ole, "OleUninitialize", None)
        hr = _bind(ole, "OleInitialize", HRESULT, PVOID)(None)
        self.sta = hr >= 0
        self.thread = get_ident()
        if hr != -2147417850:  # RPC_E_CHANGED_MODE: COM is already initialized on the caller's thread.
            check(hr, "Initialize Windows OLE")
        self.resolve = _bind(ole, "CLSIDFromProgIDEx", HRESULT, W.LPCWSTR, REFIID)
        self.create_instance = _bind(ole, "CoCreateInstance", HRESULT, REFIID, PVOID, W.DWORD, REFIID, PPVOID)

    def class_id(self, name):
        try:
            return Guid.parse(name)
        except ValueError:
            result = Guid()
            check(self.resolve(name, C.byref(result)), "Find COM class " + name)
            return result

    def create(self, class_id, iid, flags):
        result = PVOID()
        check(self.create_instance(C.byref(class_id), None, flags, C.byref(iid), C.byref(result)),
              "Create COM instance")
        return result.value

    def close(self):
        if self.sta:
            self.sta = False
            self._uninitialize()


_live_servers = {}


class ComServer:
    """Keep a Python vtable alive for every native reference to it."""

    def __init__(self, interfaces, methods, log):
        self.log = log
        self.thread = get_ident()
        self.refs = 1
        self.interfaces = {bytes(iid) for iid in (IID_UNKNOWN, *interfaces)}
        specs = ((HRESULT, (REFIID, PPVOID), self._query), (W.ULONG, (), self.add_ref),
                 (W.ULONG, (), self.release), *methods)
        self._callbacks = [self._callback(result, args, fn) for result, args, fn in specs]
        self._vtable = (PVOID * len(self._callbacks))(*(C.cast(fn, PVOID) for fn in self._callbacks))
        self._instance = C.cast(self._vtable, PVOID)
        self.pointer = C.addressof(self._instance)
        _live_servers[self.pointer] = self

    def _callback(self, result, args, fn):
        @C.WINFUNCTYPE(result, PVOID, *args)
        def callback(this, *values):
            try:
                return fn(*values)
            except Exception as error:
                self.log("Windows COM callback failed: " + str(error))
                return E_FAIL if result is HRESULT else 0
        return callback

    def _query(self, iid, out):
        if not out:
            return E_POINTER
        out[0] = None
        if not iid or bytes(iid.contents) not in self.interfaces:
            return E_NOINTERFACE
        self.add_ref()
        out[0] = self.pointer
        return 0

    def add_ref(self):
        self.refs += 1
        return self.refs

    def release(self):
        self.refs -= 1
        if not self.refs:
            _live_servers.pop(self.pointer, None)
            self.on_release()
        return self.refs

    def on_release(self):
        pass


VT_EMPTY, VT_NULL, VT_I2, VT_I4, VT_R4, VT_R8, VT_CY, VT_DATE, VT_BSTR, VT_DISPATCH = range(10)
VT_ERROR, VT_BOOL, VT_VARIANT, VT_UNKNOWN = 10, 11, 12, 13
VT_I1, VT_UI1, VT_UI2, VT_UI4, VT_I8, VT_UI8, VT_INT, VT_UINT = range(16, 24)
VT_ARRAY, VT_BYREF = 0x2000, 0x4000
_SCALARS = {VT_I1: "i1", VT_UI1: "ui1", VT_I2: "i2", VT_UI2: "ui2", VT_I4: "i4", VT_UI4: "ui4",
            VT_I8: "i8", VT_UI8: "ui8", VT_INT: "i4", VT_UINT: "ui4", VT_R4: "r4", VT_R8: "r8", VT_DATE: "r8"}


class Automation:
    def __init__(self, tjs, log):
        self.tjs, self.log = tjs, log
        self.wrap_dispatch = None
        self.get_dispatch = None
        ole = C.WinDLL("oleaut32")
        self.alloc_bstr = _bind(ole, "SysAllocStringLen", PVOID, PVOID, W.UINT)
        self.free_bstr = _bind(ole, "SysFreeString", None, PVOID)
        self.bstr_len = _bind(ole, "SysStringLen", W.UINT, PVOID)
        self.clear = _bind(ole, "VariantClear", HRESULT, PVARIANT)
        self.copy_indirect = _bind(ole, "VariantCopyInd", HRESULT, PVARIANT, PVARIANT)
        self.array_dims = _bind(ole, "SafeArrayGetDim", W.UINT, PVOID)
        self.array_lower = _bind(ole, "SafeArrayGetLBound", HRESULT, PVOID, W.UINT, C.POINTER(C.c_long))
        self.array_upper = _bind(ole, "SafeArrayGetUBound", HRESULT, PVOID, W.UINT, C.POINTER(C.c_long))
        self.array_element = _bind(ole, "SafeArrayGetElement", HRESULT, PVOID, C.POINTER(C.c_long), PVOID)
        self.create_array = _bind(ole, "SafeArrayCreateVector", PVOID, W.USHORT, C.c_long, W.ULONG)
        self.array_access = _bind(ole, "SafeArrayAccessData", HRESULT, PVOID, PPVOID)
        self.array_unaccess = _bind(ole, "SafeArrayUnaccessData", HRESULT, PVOID)

    def bstr(self, text):
        raw = text.encode("utf-16-le", "surrogatepass")
        pointer = self.alloc_bstr(raw, len(raw) // 2)
        if not pointer:
            raise TjsRuntimeError("Cannot allocate a COM string")
        return pointer

    def read_bstr(self, pointer):
        return C.string_at(pointer, self.bstr_len(pointer) * 2).decode("utf-16-le", "surrogatepass") if pointer else ""

    def error_info(self, info):
        if info.deferred_fill:
            C.WINFUNCTYPE(HRESULT, PEXCEPTION)(info.deferred_fill)(C.byref(info))
        try:
            return self.read_bstr(info.description)
        finally:
            self.free_bstr(info.source)
            self.free_bstr(info.description)
            self.free_bstr(info.help_file)

    def read(self, variant):
        kind = variant.vt
        if kind & VT_BYREF:
            value = Variant()
            try:
                check(self.copy_indirect(C.byref(value), C.byref(variant)), "Read COM reference argument")
                return self.read(value)
            finally:
                self.clear(C.byref(value))
        if kind in (VT_EMPTY, VT_ERROR):
            return None
        if kind == VT_NULL:
            return NULL
        if kind == VT_BSTR:
            return self.read_bstr(variant.pointer)
        if kind == VT_BOOL:
            return int(bool(variant.i2))
        if kind == VT_CY:
            return variant.i8 / 10000
        if kind in _SCALARS:
            return getattr(variant, _SCALARS[kind])
        if kind & VT_ARRAY:
            return self._read_array(variant.pointer, kind & ~VT_ARRAY)
        if kind in (VT_DISPATCH, VT_UNKNOWN):
            pointer = variant.pointer
            if not pointer:
                return NULL
            bridge = _live_servers.get(pointer)
            if isinstance(bridge, TjsDispatch):
                return bridge.target
            dispatch = query(pointer, IID_DISPATCH)
            if dispatch:
                if self.wrap_dispatch is not None:
                    return self.wrap_dispatch(dispatch)
                release(dispatch)
            return NULL
        raise TjsRuntimeError("Unsupported COM variant type %d" % kind)

    def _read_array(self, pointer, kind):
        if not pointer:
            return TjsArray()
        if kind not in _SCALARS and kind not in (VT_BOOL, VT_CY, VT_BSTR, VT_DISPATCH, VT_UNKNOWN, VT_VARIANT):
            raise TjsRuntimeError("Unsupported COM array element type %d" % kind)
        count = self.array_dims(pointer)
        bounds = []
        # COM indices begin with the rightmost dimension. Nest TJS arrays from the left.
        for dim in range(count, 0, -1):
            low, high = C.c_long(), C.c_long()
            check(self.array_lower(pointer, dim, C.byref(low)), "Read COM array lower bound")
            check(self.array_upper(pointer, dim, C.byref(high)), "Read COM array upper bound")
            bounds.append(range(low.value, high.value + 1))
        indices = (C.c_long * count)()

        def element():
            item = Variant()
            item.vt = kind
            output = C.byref(item) if kind == VT_VARIANT else C.byref(item.value)
            try:
                check(self.array_element(pointer, indices, output), "Read COM array element")
                return self.read(item)
            finally:
                self.clear(C.byref(item))

        def collect(depth):
            if depth == count:
                return element()
            values = []
            for index in bounds[depth]:
                indices[count - depth - 1] = index
                values.append(collect(depth + 1))
            return bytes(values) if kind == VT_UI1 and count == 1 else TjsArray(values)

        return collect(0) if count else TjsArray()

    def write(self, variant, value):
        if value is None:
            variant.vt = VT_EMPTY
        elif value is NULL:
            variant.vt = VT_NULL
        elif isinstance(value, bool):
            variant.vt, variant.i2 = VT_BOOL, -int(value)
        elif isinstance(value, int):
            if -(1 << 31) <= value < (1 << 31):
                variant.vt, variant.i4 = VT_I4, value
            else:
                variant.vt, variant.i8 = VT_I8, value
        elif isinstance(value, float):
            variant.vt, variant.r8 = VT_R8, value
        elif isinstance(value, str):
            variant.vt, variant.pointer = VT_BSTR, self.bstr(value)
        elif isinstance(value, bytes):
            pointer = self.create_array(VT_UI1, 0, len(value))
            if not pointer:
                raise TjsRuntimeError("Cannot allocate a COM byte array")
            variant.vt, variant.pointer = VT_ARRAY | VT_UI1, pointer
            if value:
                data = PVOID()
                check(self.array_access(pointer, C.byref(data)), "Access a COM byte array")
                try:
                    C.memmove(data, value, len(value))
                finally:
                    self.array_unaccess(pointer)
        else:
            pointer = self.get_dispatch(value) if self.get_dispatch is not None else None
            if pointer:
                add_ref(pointer)
            else:
                pointer = TjsDispatch(self, value).pointer
            variant.vt, variant.pointer = VT_DISPATCH, pointer

    def arguments(self, params):
        # The legacy bridge copies the referenced values into temporary TJS arguments.
        return [self.read(params.args[i]) for i in reversed(range(params.count))] if params else []

    def invoke(self, pointer, name, flags, args):
        member = DISPID(0)
        if name:
            wide = W.LPWSTR(name)
            check(call(pointer, 5, HRESULT, (REFIID, C.POINTER(W.LPWSTR), W.UINT, LCID, C.POINTER(DISPID)),
                       C.byref(IID_NULL), C.byref(wide), 1, 0, C.byref(member)), "Find COM member " + name)
        members = (Variant * len(args))()
        result, info = Variant(), ExceptionInfo()
        property_put = bool(flags & (PUT | PUTREF))
        named = DISPID(-3)
        params = DispatchParams(members, C.pointer(named) if property_put else None, len(args), int(property_put))
        try:
            for variant, value in zip(members, reversed(args)):
                self.write(variant, value)
            hr = call(pointer, 6, HRESULT,
                      (DISPID, REFIID, LCID, W.WORD, PPARAMS, PVARIANT, PEXCEPTION, C.POINTER(W.UINT)),
                      member, C.byref(IID_NULL), 0, flags, C.byref(params), C.byref(result), C.byref(info), None)
            description = self.error_info(info)
            if hr < 0:
                raise ComError(hr, "Invoke COM member " + name, description)
            return self.read(result)
        finally:
            self.clear(C.byref(result))
            for variant in members:
                self.clear(C.byref(variant))


def success(*args):
    return 0


def unsupported(*args):
    return E_NOTIMPL


_MISSING = object()


class TjsDispatch(ComServer):
    def __init__(self, automation, target, *, weak_target=False):
        self.automation = automation
        self._target = ref(target) if weak_target else lambda: target
        self.names = {}
        self.ids = {}
        super().__init__((IID_DISPATCH, IID_DISPATCH_EX), (
            (HRESULT, (C.POINTER(W.UINT),), self._type_count),
            (HRESULT, (W.UINT, LCID, PPVOID), unsupported),
            (HRESULT, (REFIID, C.POINTER(W.LPWSTR), W.UINT, LCID, C.POINTER(DISPID)), self._get_ids),
            (HRESULT, (DISPID, REFIID, LCID, W.WORD, PPARAMS, PVARIANT, PEXCEPTION, C.POINTER(W.UINT)), self._invoke),
            (HRESULT, (PVOID, W.DWORD, C.POINTER(DISPID)), self._get_dispid),
            (HRESULT, (DISPID, LCID, W.WORD, PPARAMS, PVARIANT, PEXCEPTION, PVOID), self._invoke_ex),
            (HRESULT, (PVOID, W.DWORD), unsupported),
            (HRESULT, (DISPID,), unsupported),
            (HRESULT, (DISPID, W.DWORD, C.POINTER(W.DWORD)), unsupported),
            (HRESULT, (DISPID, PPVOID), self._get_name),
            (HRESULT, (W.DWORD, DISPID, C.POINTER(DISPID)), self._next_id),
            (HRESULT, (PPVOID,), unsupported),
        ), automation.log)

    @property
    def target(self):
        target = self._target()
        return target if target is not None else NULL

    def _type_count(self, result):
        result[0] = 0
        return 0

    def _name_id(self, name, *, ensure=False, ignore_case=False):
        if self.target is NULL:
            return -1
        tjs = self.automation.tjs
        if ignore_case:
            keys = self.target.keys() if hasattr(self.target, "keys") else ()
            name = next((key for key in keys if isinstance(key, str) and key.casefold() == name.casefold()), name)
        if name not in self.ids:
            if not ensure and tjs.get_member(self.target, name, missing=_MISSING, ignore_property=True) is _MISSING:
                return -1
            identifier = len(self.ids) + 1
            self.ids[name] = identifier
            self.names[identifier] = name
        return self.ids[name]

    def _get_ids(self, iid, names, count, lcid, result):
        for i in range(count):
            result[i] = self._name_id(names[i], ignore_case=True) if i == 0 else -1
        return 0 if count == 1 and result[0] != -1 else DISP_E_UNKNOWNNAME

    def _get_dispid(self, name, flags, result):
        result[0] = self._name_id(self.automation.read_bstr(name), ensure=bool(flags & 2), ignore_case=bool(flags & 8))
        return 0 if result[0] != -1 else DISP_E_UNKNOWNNAME

    def _get_name(self, identifier, result):
        name = self.names.get(identifier)
        if name is None:
            return DISP_E_MEMBERNOTFOUND
        result[0] = self.automation.bstr(name)
        return 0

    def _next_id(self, flags, identifier, result):
        if hasattr(self.target, "keys"):
            for name in self.target.keys():
                self._name_id(str(name), ensure=True)
        identifier = max(1, identifier + 1)
        if identifier > len(self.names):
            return 1  # S_FALSE
        result[0] = identifier
        return 0

    def _invoke(self, identifier, iid, lcid, flags, params, result, info, arg_error):
        return self._invoke_ex(identifier, lcid, flags, params, result, info, None)

    def _invoke_ex(self, identifier, lcid, flags, params, result, info, provider):
        if get_ident() != self.thread:
            return E_FAIL
        name = self.names.get(identifier)
        if name is None and identifier != 0:
            return DISP_E_MEMBERNOTFOUND
        tjs = self.automation.tjs
        try:
            args = self.automation.arguments(params.contents if params else None)
            if flags & (PUT | PUTREF):
                if name is None or len(args) != 1:
                    return DISP_E_BADPARAMCOUNT
                tjs.set_member(self.target, name, args[0])
                return 0
            value = self.target if identifier == 0 else tjs.get_member(self.target, name, missing=_MISSING)
            if value is _MISSING:
                return DISP_E_MEMBERNOTFOUND
            if flags & METHOD and hasattr(value, "call"):
                value = tjs.call_function(value, self.target, args)
            elif flags & METHOD and not flags & GET:
                return DISP_E_MEMBERNOTFOUND
            if result:
                self.automation.write(result.contents, value)
            return 0
        except Exception as error:
            if info:
                info.contents.description = self.automation.bstr(str(error))
                info.contents.scode = DISP_E_EXCEPTION
            return DISP_E_EXCEPTION
