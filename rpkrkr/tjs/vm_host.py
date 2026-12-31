"""CPython bytecode slices over live register objects."""

from functools import lru_cache
from struct import Struct
import sys

from . import native_accel
from . import interp as _interp
from .interp import NULL


_SYMBOLS = (
    "PyTuple_GetItem", "PyTuple_Size", "PyObject_Type", "PyBytes_AsStringAndSize",
    "PyByteArray_Size", "PyByteArray_AsString", "PyList_GetItem", "PyDict_GetItemWithError",
    "PyDict_SetItem", "PyDict_DelItem", "PyDict_Next", "PyLong_AsLong",
    "PyLong_AsLongLongAndOverflow", "PyLong_FromLongLong", "PyObject_IsTrue",
    "PyObject_RichCompare", "PyNumber_Add", "PyErr_Occurred",
    "PyErr_Clear", "PyErr_SetString", "Py_IncRef", "Py_DecRef", "PyCFunction_NewEx",
    "PyList_SetItem", "PyList_Size",
)
_OPS = dict(zip(
    "STOP NOP CONST CP CL TT TF CEQ CDEQ CLT CGT SETF SETNF LNOT NF JF JNF JMP "
    "INC DEC ADD SUB MUL LOR LAND CHS NUM INT CHKINV SRV RET".split(), range(31)))
_OPS["DEBUGGER"] = _OPS["NOP"]
_STRING_READS = {"GPD": 31, "GPI": 32, "GPDS": 31, "GPIS": 32}
_STRING_DIRECT_READS = {"GPD", "GPDS"}
_STRING_SYMBOLS = ("PyUnicode_GetLength", "PyUnicode_ReadChar", "PyUnicode_FromOrdinal",
                   "PyUnicode_CompareWithASCIIString")
_STRING_RUNNER = "_run_tjs_bytecode_string_slice"
_STRING_ABSENT = object()
_STRING_INTERPRETER = _interp.Interpreter
_STRING_METHODS = {name: vars(_STRING_INTERPRETER).get(name, _STRING_ABSENT) for name in (
    "__getattribute__", "__dict__", "read_member", "get_member", "_check_object",
)}
_STRING_METHOD_CODE = {name: method.__code__ for name, method in _STRING_METHODS.items()
                       if hasattr(method, "__code__")}
_STRING_GLOBALS = {name: vars(_interp)[name] for name in (
    "TjsObject", "TjsArray", "TjsClass", "BoundMethod", "NativeClass", "NativeFunction",
    "SuperProxy", "_ASTRAL_CHAR", "_string_index",
)}
_STRING_INDEX_CODE = _interp._string_index.__code__
_JUMPS = {"JF", "JNF", "JMP"}
_TWO_REGS = {"CP", "CEQ", "CDEQ", "CLT", "CGT", "ADD", "SUB", "MUL", "LOR", "LAND"}
_NO_REGS = {"NOP", "DEBUGGER", "NF", "RET"}
_RECORD = CHECKPOINT = Struct("<4I")
_MAX_SLICE = 16384
_MIN_RUN = 4
_PACKET_LIMIT = 4 * 1024 * 1024
_CACHE_BYTES = 8 * 1024 * 1024
_CACHE_ENTRIES = 64
_UNAVAILABLE = 5
_DEFER_FIRST_USE = True
_CONSTANT_TYPES = (type(None), bool, int, float, str, bytes)


@lru_cache(maxsize=1)
def _bind():
    library = native_accel.native_library()
    if library is None:
        return None
    try:
        import ctypes
    except ImportError:
        return None

    env = (None, False, True, NULL, 0, 1, int, float, str, bytes, TypeError, library)
    for version, symbols in ((2, _SYMBOLS + _STRING_SYMBOLS), (1, _SYMBOLS)):
        try:
            bootstrap = getattr(library, f"rpkrkr_tjs_host_vm_v{version}")
            table_type = ctypes.c_void_p * len(symbols)
            table = table_type(*(ctypes.cast(getattr(ctypes.pythonapi, name), ctypes.c_void_p).value
                                 for name in symbols))
            prototype = ctypes.PYFUNCTYPE(ctypes.c_int, ctypes.POINTER(table_type), ctypes.c_uint32,
                                          ctypes.py_object, ctypes.py_object)
            setup = prototype(ctypes.cast(bootstrap, ctypes.c_void_p).value)
            result = [None]
            bindings = env + ("",) if version == 2 else env
            if setup(ctypes.byref(table), ctypes.sizeof(table), bindings, result) == 1 and callable(result[0]):
                return result[0]
        except native_accel._BACKEND_UNAVAILABLE:
            continue
    return None


def runtime_semantics(interp):
    return (getattr(interp, "_native_binop", None) is None and not interp._trace_stack
            and sys.gettrace() is None and sys.getprofile() is None)


def _cpython_available():
    return (sys.implementation.name == "cpython" and sys.version_info >= (3, 10)
            and getattr(sys, "_is_gil_enabled", lambda: True)()
            and sys.gettrace() is None and sys.getprofile() is None)


def runner(interp=None):
    if not _cpython_available() or not native_accel.native_enabled() or native_accel.is_web():
        return None
    if interp is not None and not runtime_semantics(interp):
        return None
    return _bind()


_DEFAULT_RUNNER = runner


def has_string_members(run):
    return callable(run) and getattr(run, "__name__", None) == _STRING_RUNNER


def string_backend_available():
    # Use the cached stock binding without probing per-frame semantics. An
    # overridden runner is checked when the frame reaches its admission point.
    return runner is not _DEFAULT_RUNNER or _cpython_available() and has_string_members(_bind())


def string_semantics(interp):
    if type(interp) is not _STRING_INTERPRETER:
        return False
    cls = vars(_STRING_INTERPRETER)
    if any(cls.get(name, _STRING_ABSENT) is not method for name, method in _STRING_METHODS.items()):
        return False
    if any(cls[name].__code__ is not code for name, code in _STRING_METHOD_CODE.items()):
        return False
    overrides = vars(interp)
    if type(overrides) is not dict:
        return False
    # A host can write the instance dictionary directly. Iteration avoids
    # invoking custom equality before the VM commits the next instruction.
    for name in overrides:
        if type(name) is not str or name in ("read_member", "get_member", "_check_object"):
            return False
    globals_ = vars(_interp)
    return (all(globals_.get(name) is value for name, value in _STRING_GLOBALS.items())
            and _interp._string_index.__code__ is _STRING_INDEX_CODE)


def _supported(op, args, pool, *, strings=False):
    if strings and op in _STRING_READS:
        if op not in _STRING_DIRECT_READS:
            return True
        index = args[2]
        return 0 <= index < len(pool) and type(pool[index]) is str and pool[index] in ("length", "count")
    if op not in _OPS:
        return False
    if op == "CONST":
        index = args[1]
        return 0 <= index < len(pool) and (type(pool[index]) in _CONSTANT_TYPES or pool[index] is NULL)
    return True


class HostPlan:
    __slots__ = ("program", "starts", "size", "string_members")

    def __init__(self, operations, pool, *, strings=False):
        self.program = None
        if len(operations) < _MIN_RUN:
            return
        rows = list(operations.items())
        maximum = rows[-1][1][2]
        if maximum <= 0 or maximum * _RECORD.size > _PACKET_LIMIT:
            return
        pending = set()
        run = 0
        stops = set()
        backedges = {}
        for address, (op, args, following) in rows:
            if not _supported(op, args, pool, strings=strings):
                stops.add(address)
            elif op in _JUMPS and address + args[0] <= address:
                backedges[address + args[0]] = address
        edge = -1
        for address, _ in rows:
            if address in stops:
                edge = -1
            else:
                edge = max(edge, backedges.get(address, -1))
                if address <= edge:
                    pending.add(address)
        for address, (op, _, _) in reversed(rows):
            if address in stops or op in ("RET", "JMP"):
                run = 0
            if address not in stops:
                run += 1
            if run >= _MIN_RUN:
                pending.add(address)
        if not pending:
            return
        self.starts = pending
        slots = {}

        def slot(key):
            return slots.setdefault(key, len(slots))

        self.string_members = False
        program = bytearray(maximum * _RECORD.size)
        for address, (op, args, following) in rows:
            if address in stops:
                continue
            first = second = 0
            if op in _STRING_READS:
                self.string_members = True
                first, obj = slot(args[0]), slot(args[1])
                member = args[2] if op in _STRING_DIRECT_READS else slot(args[2])
                if obj > 65535 or member > 65535:
                    return
                second = obj | (member << 16)
                _RECORD.pack_into(program, address * _RECORD.size, _STRING_READS[op], following, first, second)
                continue
            if op in _JUMPS:
                first = address + args[0]
            elif op not in _NO_REGS:
                first = slot(args[0])
                if op == "CONST":
                    second = args[1]
                elif op in _TWO_REGS:
                    second = slot(args[1])
            _RECORD.pack_into(program, address * _RECORD.size, _OPS[op], following, first, second)
        self.program = (bytes(program), tuple(slots))
        self.size = (sys.getsizeof(self) + sys.getsizeof(self.starts) + sys.getsizeof(self.program)
                     + sum(map(sys.getsizeof, self.program)))

