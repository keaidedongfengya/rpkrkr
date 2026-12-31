"""Loader and interpreter for the KiriKiri Z TJS2 100 bytecode format."""

import struct
import sys
from collections import OrderedDict
from dataclasses import InitVar, dataclass
from functools import cached_property

from . import interp as _interp
from . import native_accel, vm_host, vm_native
from .interp import (BoundMethod, CallArguments, Interpreter, NativeClass, NativeFunction, PropertyRef, TjsArray,
                     TjsClass, TjsObject, TjsRuntimeError, NULL, _Throw, _utf16_units, to_bool, to_int, to_num, to_str)


class BytecodeError(TjsRuntimeError):
    pass


# tjsInterCodeGen.h expands each arithmetic opcode into four variants.
_FAMILIES = "INC DEC LOR LAND BOR BXOR BAND SAR SAL SR ADD SUB MOD DIV IDIV MUL".split()
_OPCODES = "NOP CONST CP CL CCL TT TF CEQ CDEQ CLT CGT SETF SETNF LNOT NF JF JNF JMP".split()
_OPCODES += [name + suffix for name in _FAMILIES for suffix in ("", "PD", "PI", "P")]
_OPCODES += ("BNOT TYPEOF TYPEOFD TYPEOFI EVAL EEXP CHKINS ASC CHR NUM CHS INV CHKINV "
             "INT REAL STR OCTET CALL CALLD CALLI NEW GPD SPD SPDE SPDEH GPI SPI SPIE "
             "GPDS SPDS GPIS SPIS SETP GETP DELD DELI SRV RET ENTRY EXTRY THROW "
             "CHGTHIS GLOBAL ADDCI REGMEMBER DEBUGGER").split()
_WIDTH = {}
for width, names in enumerate(("NOP NF RET EXTRY REGMEMBER DEBUGGER", "CL TT TF SETF SETNF LNOT JF JNF JMP "
                               "BNOT TYPEOF EVAL EEXP ASC CHR NUM CHS INV CHKINV INT REAL STR OCTET SRV THROW GLOBAL",
                               "CONST CP CCL CEQ CDEQ CLT CGT CHKINS CHGTHIS ENTRY ADDCI GETP SETP",
                               "GPD GPDS GPI GPIS SPD SPDE SPDEH SPDS SPI SPIE SPIS TYPEOFD TYPEOFI DELD DELI"), 1):
    _WIDTH.update(dict.fromkeys(names.split(), width))
for _name in _FAMILIES:
    _base = 2 if _name in ("INC", "DEC") else 3
    _WIDTH.update({_name: _base, _name + "PD": _base + 2, _name + "PI": _base + 2,
                   _name + "P": _base + 1})

_BINARY = dict(zip("BOR BXOR BAND SAR SAL SR ADD SUB MOD DIV IDIV MUL".split(),
                   "T_VERTLINE T_CHEVRON T_AMPERSAND T_RARITHSHIFT T_LARITHSHIFT T_RBITSHIFT "
                   "T_PLUS T_MINUS T_PERCENT T_SLASH T_IDIV T_ASTERISK".split()))
_COMPARE = {"CEQ": "T_EQUALEQUAL", "CDEQ": "T_DISCEQUAL", "CLT": "T_LT", "CGT": "T_GT"}
_CONVERSIONS = {"LNOT": lambda value: int(not to_bool(value)), "BNOT": lambda value: ~to_int(value),
                "ASC": lambda value: ord((_utf16_units(to_str(value)) or "\0")[0]),
                "CHR": lambda value: chr(to_int(value) & 0xffff), "NUM": to_num,
                "CHS": lambda value: -to_num(value), "INT": to_int, "REAL": lambda value: float(to_num(value)),
                "STR": to_str, "OCTET": lambda value: value if isinstance(value, bytes) else to_str(value).encode("latin-1", "replace")}
_GET = {"GPD", "GPDS", "GPI", "GPIS", "TYPEOFD", "TYPEOFI", "DELD", "DELI"}
_SET = {"SPD", "SPDE", "SPDEH", "SPDS", "SPI", "SPIE", "SPIS"}
_CALL = {"CALL", "CALLD", "CALLI", "NEW"}
_CONTEXT_NAMES = (
    "top level script", "function", "function expression", "property",
    "property setter", "property getter", "class", "super class getter proxy",
)
_INSTRUCTION_LIMIT = 1_000_000
_INTERPRETER_BINOP = Interpreter.binop


_HOST_UNSEEN = object()
_HOST_SEEN = object()
_HOST_PORTABLE_REPEATED = object()
_HOST_ADMISSION = (_HOST_SEEN, _HOST_PORTABLE_REPEATED)
_HOST_TO_BOOL = to_bool
_HOST_TO_NUM = to_num
_HOST_TO_INT = to_int
_HOST_NULL = NULL
_HOST_INTERP_HELPERS = (_interp.to_num, _interp.to_int, _interp.to_str, _interp.equal,
                        _interp.strict_equal, _interp._signed_int)
_HOST_MAPPINGS = tuple((mapping, tuple(item for entry in mapping.items() for item in entry))
                       for mapping in (_COMPARE, _BINARY, _CONVERSIONS))


def _host_semantics():
    return (to_bool is _HOST_TO_BOOL and to_num is _HOST_TO_NUM and to_int is _HOST_TO_INT
            and NULL is _HOST_NULL and _interp.NULL is _HOST_NULL
            and _COMPARE is _HOST_MAPPINGS[0][0] and _BINARY is _HOST_MAPPINGS[1][0]
            and _CONVERSIONS is _HOST_MAPPINGS[2][0]
            and _interp.to_num is _HOST_INTERP_HELPERS[0]
            and _interp.to_int is _HOST_INTERP_HELPERS[1]
            and _interp.to_str is _HOST_INTERP_HELPERS[2]
            and _interp.equal is _HOST_INTERP_HELPERS[3]
            and _interp.strict_equal is _HOST_INTERP_HELPERS[4]
            and _interp._signed_int is _HOST_INTERP_HELPERS[5])


class _Reader:
    def __init__(self, raw):
        self.raw = memoryview(raw)
        self.pos = 0

    def read(self, size):
        if size < 0 or size > len(self.raw) - self.pos:
            raise BytecodeError("Truncated or invalid TJS2 chunk")
        start = self.pos
        self.pos += size
        return self.raw[start:self.pos]

    def int(self):
        return struct.unpack("<i", self.read(4))[0]

    def array(self, fmt, count):
        return tuple(item[0] for item in struct.iter_unpack("<" + fmt, self.read(struct.calcsize("<" + fmt) * count)))

    def chunk(self, tag, size_includes_header=True):
        if bytes(self.read(4)) != tag:
            raise BytecodeError("Missing TJS2 chunk " + tag.decode("ascii"))
        return _Reader(self.read(self.int() - (8 if size_includes_header else 0)))

    def end(self):
        if self.pos != len(self.raw):
            raise BytecodeError("Unexpected trailing data in TJS2 chunk")


def _at(items, index):
    if index < 0 or index >= len(items):
        raise BytecodeError("Invalid TJS2 constant or object index: %d" % index)
    return items[index]


def _string_data(reader, strings):
    count = reader.int()
    if count < 0 or count > (len(reader.raw) - reader.pos) // 4:
        raise BytecodeError("Invalid TJS2 string or octet count")
    values = []
    for _ in range(count):
        size = reader.int() * (2 if strings else 1)
        raw = bytes(reader.read(size))
        reader.read(-size % 4)
        values.append(raw.decode("utf-16-le", errors="surrogatepass") if strings else raw)
    return values


def _constant_pools(reader):
    pools = {}
    for kind, fmt in ((6, "b"), (7, "h"), (8, "i"), (9, "q"), (5, "d")):
        count = reader.int()
        pools[kind] = reader.array(fmt, count)
        reader.read(-(count * struct.calcsize("<" + fmt)) % 4)
    pools[3] = _string_data(reader, True)
    pools[4] = _string_data(reader, False)
    reader.end()
    return pools


@dataclass
class _Code:
    name: str
    kind: int
    parent: int
    argc: int
    rest: int
    collapse: int
    pool: list
    instructions: InitVar[dict | bytes]
    members: dict
    setter: int
    getter: int

    def __post_init__(self, instructions):
        if type(instructions) is bytes:
            self._validated_words = instructions
        else:
            self.operations = instructions

    @cached_property
    def operations(self):
        # The original word stream was validated at load time. Construct the
        # Python dispatch mapping only for a context that actually needs it.
        return _operations(_unpack_words(self._validated_words), self.name)


def _unpack_words(raw):
    return struct.unpack(f"<{len(raw) // 2}h", raw)


def _operations(words, context):
    instructions = {}
    pc = 0
    while pc < len(words):
        op = _at(_OPCODES, words[pc])
        if op in _CALL:
            fixed = 4 if op in ("CALLD", "CALLI") else 3
            argc = _at(words, pc + fixed)
            width = fixed + 1
            if argc >= 0:
                width += argc
            elif argc == -2:
                count = _at(words, pc + width)
                if count < 0:
                    raise BytecodeError("Invalid TJS2 spread argument count")
                width += 1 + count * 2
            elif argc != -1:
                raise BytecodeError("Invalid TJS2 call argument count")
        elif op in _WIDTH:
            width = _WIDTH[op]
        else:
            raise BytecodeError("Unsupported TJS2 opcode %s in %s at word %d" % (op, context, pc))
        if pc + width > len(words):
            raise BytecodeError("Truncated TJS2 instruction " + op)
        instructions[pc] = (op, words[pc + 1:pc + width], pc + width)
        pc += width
    for address, (op, args, _) in instructions.items():
        if op in ("JF", "JNF", "JMP", "ENTRY") and address + args[0] not in instructions:
            raise BytecodeError("Invalid TJS2 jump target in " + context)
    return instructions


_VALIDATE_MAGIC = 0x32545654
_VALIDATE_HEADER = struct.Struct("<4I")
_VALIDATE_WIDTHS = bytes(127 if op in ("CALLD", "CALLI") else 126 if op in _CALL else
                         _WIDTH[op] | (128 if op in ("JF", "JNF", "JMP", "ENTRY") else 0) for op in _OPCODES)
_MAX_VALIDATE_WORDS = (4 * 1024 * 1024 - _VALIDATE_HEADER.size - len(_VALIDATE_WIDTHS)) // 3


def _native_validate(raw, count, runner):
    if runner is None:
        return False
    try:
        packet = bytearray(_VALIDATE_HEADER.size + len(_VALIDATE_WIDTHS) + 3 * count)
        _VALIDATE_HEADER.pack_into(packet, 0, _VALIDATE_MAGIC, count, len(_VALIDATE_WIDTHS), 0)
        code_offset = _VALIDATE_HEADER.size + len(_VALIDATE_WIDTHS)
        packet[_VALIDATE_HEADER.size:code_offset] = _VALIDATE_WIDTHS
        packet[code_offset:code_offset + len(raw)] = raw
        if not runner(packet) or len(packet) != code_offset + 3 * count:
            return False
        magic, words, kinds, instructions = _VALIDATE_HEADER.unpack_from(packet)
        return (magic, words, kinds) == (_VALIDATE_MAGIC, count, len(_VALIDATE_WIDTHS)) and 1 <= instructions <= count
    except (MemoryError, OSError, OverflowError, RuntimeError, ValueError):
        return False


def _objects(reader, pools):
    objects = []
    top, total = reader.int(), reader.int()
    if total < 0 or total > (len(reader.raw) - reader.pos) // 8:
        raise BytecodeError("Invalid TJS2 object count")
    member_refs = []
    runner = False
    minimum_words = 512 if native_accel.is_web() else 64
    for _ in range(total):
        obj = reader.chunk(b"TJS2", size_includes_header=False)
        parent, name_id, kind, _, _, _, argc, rest, collapse, setter, getter, _ = obj.array("i", 12)
        name = _at(pools[3], name_id) if name_id >= 0 else "<anonymous>"
        if not 0 <= kind <= 7:
            raise BytecodeError("Unsupported TJS2 context type %d in %s" % (kind, name))
        obj.read(obj.int() * 8)
        count = obj.int()
        raw_words = obj.read(count * 2)
        obj.read((count & 1) * 2)
        values = obj.array("h", obj.int() * 2)
        constants = []
        for constant_type, index in zip(values[::2], values[1::2]):
            if constant_type == 1:
                constants.append(NULL)
            elif constant_type in (0, -1):
                constants.append(None)
            elif constant_type in (2, 10):
                if not 0 <= index < total:
                    raise BytecodeError("Invalid TJS2 function reference")
                constants.append((index,))
            elif constant_type in pools:
                constants.append(_at(pools[constant_type], index))
            else:
                raise BytecodeError("Unsupported TJS2 constant type %d" % constant_type)
        obj.read(obj.int() * 4)
        refs = obj.array("i", obj.int() * 2)
        for name_id, value_id in zip(refs[::2], refs[1::2]):
            member_refs.append((parent, _at(pools[3], name_id), value_id))
        obj.end()
        if not 0 <= argc < 32768:
            raise BytecodeError("Invalid TJS2 declared argument count")
        for accessor in (setter, getter):
            if not -1 <= accessor < total:
                raise BytecodeError("Invalid TJS2 property accessor")
        operations = None
        if minimum_words <= count <= _MAX_VALIDATE_WORDS:
            if runner is False:
                runner = native_accel.vm_validation_runner()
            if runner is not None:
                if _native_validate(raw_words, count, runner):
                    operations = bytes(raw_words)
                else:
                    # Optional kernels predating validation reject this packet.
                    # Carry on with the normal loader for the rest of this file.
                    runner = None
        if operations is None:
            operations = _operations(_unpack_words(raw_words), name)
        objects.append(_Code(name, kind, parent, argc, rest, collapse, constants, operations, {}, setter, getter))
    reader.end()
    for parent, name, index in member_refs:
        _at(objects, index)
        _at(objects, parent).members[name] = index
    if top != -1:
        _at(objects, top)
    return top, objects


class _ThisAndGlobal(TjsObject):
    def __init__(self, this, globals, interpreter):
        super().__init__()
        self.this = this
        self.globals = globals
        self.interpreter = interpreter

    def get(self, name):
        if isinstance(self.this, TjsObject):
            value = self.this.get(name)
            if value is not None or self.this.has(name):
                return value
        return self.globals.get(name)

    def has(self, name):
        return (isinstance(self.this, TjsObject) and self.this.has(name)) or self.globals.has(name)

    def set(self, name, value):
        target = self.this if isinstance(self.this, TjsObject) else self.globals
        self.interpreter.set_member(target, name, value)

    def set_raw(self, name, value):
        target = self.this if isinstance(self.this, TjsObject) else self.globals
        self.interpreter.set_member(target, name, value, ignore_property=True)


class _BytecodeClass(TjsClass):
    def __init__(self, vm, index):
        super().__init__(vm.objects[index].name)
        self.vm = vm
        self.index = index

    def initialize(self, interp, this, args):
        self.call(interp, this, [])
        constructor = self.lookup(self.name, this)
        if hasattr(constructor, "call"):
            constructor.call(interp, this, args)

    def call(self, interp, this, args):
        if not isinstance(this, TjsObject):
            raise TjsRuntimeError("Missing instance for compiled class " + self.name)
        return self.vm.run(self.index, this, args)

    def lookup(self, name, instance):
        index = self.vm.objects[self.index].members.get(name)
        if index is not None:
            return self.vm.member(index, instance)
        return super().lookup(name, instance)


class _VM:
    def __init__(self, interpreter, objects, filename):
        self.interp = interpreter
        self.objects = objects
        self.filename = filename
        self.functions = [
            _BytecodeClass(self, i) if code.kind == 6 else
            NativeFunction(code.name, lambda this, args, i=i: self.run(i, this, args))
            for i, code in enumerate(objects)]
        self.instructions = 0
        self.depth = 0
        self.native_plans = {}
        self.host_plans = OrderedDict()
        self.host_plan_bytes = 0

    def run(self, index, this, args):
        if self.depth >= self.interp.max_depth:
            raise BytecodeError("TJS2 bytecode call stack limit exceeded")
        if self.depth == 0:
            self.instructions = 0
        self.depth += 1
        code = self.objects[index]
        try:
            if self.interp.trace_enabled:
                name = code.name
                if code.kind in (4, 5) and 0 <= code.parent < len(self.objects):
                    name = self.objects[code.parent].name
                # TJS2100 stores instruction positions, but not the source line table.
                with self.interp.trace_frame(self.filename, 1, _CONTEXT_NAMES[code.kind], name):
                    return self._run(code, this, args)
            return self._run(code, this, args)
        finally:
            self.depth -= 1

    def _constant(self, code, index):
        value = _at(code.pool, index)
        if isinstance(value, tuple):
            index = value[0]
            if self.objects[index].kind == 3:
                return self.member(index, None)
            return self.functions[index]
        return value

    def member(self, index, this):
        code = self.objects[index]
        if code.kind == 3:
            getter = self.functions[code.getter] if code.getter >= 0 else None
            setter = self.functions[code.setter] if code.setter >= 0 else None
            return PropertyRef(getter, setter, this)
        value = self.functions[index]
        return BoundMethod(value, this) if isinstance(value, NativeFunction) else value

    def _get_property(self, prop, this):
        return self.interp.read_property_ref(prop, this)

    def _set_property(self, prop, value, this):
        self.interp.write_property_ref(prop, value, this)

    def _change(self, op, left, right=None):
        if op in ("INC", "DEC"):
            return to_num(left) + (1 if op == "INC" else -1)
        if op == "LOR":
            return int(to_bool(left) or to_bool(right))
        if op == "LAND":
            return int(to_bool(left) and to_bool(right))
        return self.interp.binop(_BINARY[op], left, right)

    def _args(self, arg_words, reg, args, rest):
        count, *words = arg_words
        if count == -1:
            return args.refreshed() if isinstance(args, CallArguments) else args
        if count == 0:
            return []
        result = CallArguments()
        if count >= 0:
            for index in words:
                result.append_bound(reg, index, reg.get(index))
            return result
        for kind, index in zip(words[1::2], words[2::2]):
            if kind == 0:
                result.append_bound(reg, index, reg.get(index))
            elif kind == 1:
                value = reg.get(index)
                if not isinstance(value, TjsArray):
                    raise BytecodeError("TJS2 spread expects an Array")
                result.extend_array(value.items)
            elif kind == 2:
                result.extend_forwarded(args, max(0, rest))
            else:
                raise BytecodeError("Invalid TJS2 argument type")
        return result

    def _native_plan(self, code, *, web=False):
        key = id(code), web
        if key not in self.native_plans:
            try:
                plan = vm_native.VMPlan(code.operations, code.pool, web=web)
            except (MemoryError, OverflowError):
                plan = None
            self.native_plans[key] = plan if plan is not None and plan.template is not None else None
        return self.native_plans[key]

    def _native_execution(self, code):
        if len(code.operations) < 2 or not native_accel.native_enabled() or not self._native_semantics():
            return None, None
        if native_accel.is_web():
            plan = self._native_plan(code, web=True)
            if plan is not None:
                runner = native_accel.vm_packet_runner()
                if runner is not None:
                    return plan, runner
            return None, None
        runner = native_accel.vm_packet_runner()
        return (self._native_plan(code), runner) if runner is not None else (None, None)

    def _native_semantics(self):
        return (type(self) is _VM and getattr(self.interp.binop, "__func__", None) is _INTERPRETER_BINOP
                and getattr(self._change, "__func__", None) is _VM_CHANGE
                and getattr(self._constant, "__func__", None) is _VM_CONSTANT)

    def _numeric_semantics(self):
        if (type(self.interp) is not Interpreter or not self._native_semantics()
                or not _host_semantics() or getattr(self.interp, "_native_binop", None) is not None
                or sys.gettrace() is not None or sys.getprofile() is not None):
            return False
        # The portable packet interprets numeric operations without consulting
        # these Python dispatch tables. A host call can edit them in place.
        for mapping, originals in _HOST_MAPPINGS:
            if 2 * len(mapping) != len(originals):
                return False
            for offset, (key, value) in enumerate(mapping.items()):
                if key is not originals[2 * offset] or value is not originals[2 * offset + 1]:
                    return False
        return True

    def _remember_host_plan(self, key, plan, size=0):
        previous = self.host_plans.pop(key, None)
        if previous is not None and previous not in _HOST_ADMISSION:
            self.host_plan_bytes -= previous.size
        while (len(self.host_plans) >= vm_host._CACHE_ENTRIES
               or self.host_plan_bytes + size > vm_host._CACHE_BYTES):
            _, removed = self.host_plans.popitem(last=False)
            if removed is not None and removed not in _HOST_ADMISSION:
                self.host_plan_bytes -= removed.size
        self.host_plans[key] = plan
        self.host_plan_bytes += size

    def _host_execution(self, code, *, portable=None):
        if (type(self) is not _VM or type(self.interp) is not Interpreter
                or not native_accel.native_enabled() or native_accel.is_web()):
            return None, None
        key = id(code)
        plan = self.host_plans.get(key, _HOST_UNSEEN)
        if vm_host._DEFER_FIRST_USE:
            if plan is _HOST_UNSEEN:
                # Avoid translating code at load time or on a one-off call.
                self._remember_host_plan(key, _HOST_SEEN)
                return None, None
            if portable is not None and plan is _HOST_SEEN:
                # The portable backend already handles this frame. Wait for
                # another call before classifying its cycle and making a second plan.
                self._remember_host_plan(key, _HOST_PORTABLE_REPEATED)
                return None, None
        if plan is None:
            self.host_plans.move_to_end(key)
            return None, None
        if not self._native_semantics():
            return None, None
        runner = vm_host.runner(self.interp)
        if runner is None:
            return None, None
        strings = vm_host.has_string_members(runner)
        if portable is not None and (not strings or not portable.prefer_host):
            return None, None
        if plan is _HOST_UNSEEN or plan in _HOST_ADMISSION:
            try:
                plan = vm_host.HostPlan(code.operations, code.pool, strings=strings)
            except (MemoryError, OverflowError):
                plan = None
            if plan is not None and (plan.program is None or plan.size > vm_host._CACHE_BYTES):
                plan = None
            self._remember_host_plan(key, plan, plan.size if plan is not None else 0)
        else:
            self.host_plans.move_to_end(key)
        if (plan is None or plan.string_members and not strings
                or portable is not None and not plan.string_members):
            return None, None
        return plan, runner

    def _run(self, code, this, args):
        interp = self.interp
        reg = {-1: this, -2: _ThisAndGlobal(this, interp.globals, interp), 0: None}
        reg.update({-3 - i: value for i, value in enumerate(args[:code.argc])})
        if code.collapse >= 0:
            reg[-3 - code.collapse] = TjsArray(args[code.collapse:])
        if code.kind != 6:
            for name, index in code.members.items():
                this.set(name, self.member(index, this))
        flag = False
        returned = None
        handlers = []
        pc = 0
        native, runner = self._native_execution(code)
        host = host_runner = None
        if (native is None or native.short_numeric_runs and native._prefer_host is not False
                and vm_host.string_backend_available()):
            host, host_runner = self._host_execution(code, portable=native)
        if host is not None:
            try:
                output = bytearray(vm_host.CHECKPOINT.size)
            except MemoryError:
                host = None
            else:
                native = None
        exposed = False
        short_slices = 0
        while pc in code.operations:
            if host is not None and pc in host.starts and self.instructions < _INSTRUCTION_LIMIT:
                if (not self._native_semantics() or not _host_semantics()
                        or not vm_host.runtime_semantics(interp)):
                    host = None
                else:
                    budget = min(vm_host._MAX_SLICE, _INSTRUCTION_LIMIT - self.instructions)
                    if host.string_members:
                        returned = host_runner(*host.program, code.pool, reg, returned, pc, flag, budget,
                                               _HOST_MAPPINGS, exposed, output, vm_host.string_semantics(interp))
                    else:
                        returned = host_runner(*host.program, code.pool, reg, returned, pc, flag, budget,
                                               _HOST_MAPPINGS, exposed, output)
                    pc, flag, steps, status = vm_host.CHECKPOINT.unpack_from(output)
                    flag = bool(flag)
                    self.instructions += steps
                    if status == vm_native._RETURNED:
                        return returned
                    if status == vm_native._FELL_OFF:
                        break
                    short_slices = short_slices + 1 if steps < vm_host._MIN_RUN else 0
                    if status == vm_host._UNAVAILABLE or short_slices >= 3:
                        host = None
            if native is not None and pc in native.starts and self.instructions < _INSTRUCTION_LIMIT:
                checkpoint = None
                if self._numeric_semantics() and (not exposed or all(type(key) is int for key in reg)):
                    checkpoint = native.run(runner, pc, flag, _INSTRUCTION_LIMIT - self.instructions, reg, returned)
                if checkpoint is None:
                    native = None
                else:
                    pc, flag, steps, status, returned = checkpoint
                    self.instructions += steps
                    if status == vm_native._RETURNED:
                        return returned
                    if status == vm_native._FELL_OFF:
                        break
                    short_slices = short_slices + 1 if steps < native.minimum else 0
                    if short_slices >= 3:
                        native = None
            self.instructions += 1
            if self.instructions > _INSTRUCTION_LIMIT:
                raise BytecodeError("TJS2 bytecode instruction limit exceeded")
            op, p, following = code.operations[pc]
            try:
                if op == "RET":
                    return returned
                if op == "ENTRY":
                    handlers.append((pc + p[0], p[1]))
                elif op == "EXTRY":
                    if not handlers:
                        raise BytecodeError("Unmatched TJS2 exception block in " + code.name)
                    handlers.pop()
                elif op == "THROW":
                    raise _Throw(reg.get(p[0]))
                elif op == "CONST":
                    reg[p[0]] = self._constant(code, p[1])
                elif op == "CP":
                    reg[p[0]] = reg.get(p[1])
                elif op == "CL":
                    reg.pop(p[0], None)
                elif op == "CCL":
                    for index in range(p[0], p[0] + p[1]):
                        reg.pop(index, None)
                elif op in ("TT", "TF"):
                    flag = to_bool(reg.get(p[0])) == (op == "TT")
                elif op in _COMPARE:
                    flag = bool(interp.binop(_COMPARE[op], reg.get(p[0]), reg.get(p[1])))
                elif op in ("SETF", "SETNF"):
                    reg[p[0]] = int(flag == (op == "SETF"))
                elif op == "NF":
                    flag = not flag
                elif op in ("JF", "JNF", "JMP"):
                    if op == "JMP" or flag == (op == "JF"):
                        following = pc + p[0]
                elif op in _CONVERSIONS:
                    reg[p[0]] = _CONVERSIONS[op](reg.get(p[0]))
                elif op == "TYPEOF":
                    reg[p[0]] = interp.type_name(reg.get(p[0]))
                elif op in ("EVAL", "EEXP"):
                    value = interp.eval_operator(reg.get(p[0]), this, result_required=(op == "EVAL"))
                    if op == "EVAL":
                        reg[p[0]] = value
                elif op in _FAMILIES:
                    reg[p[0]] = self._change(op, reg.get(p[0]), reg.get(p[1]) if len(p) > 1 else None)
                elif op.endswith(("PD", "PI")) and op[:-2] in _FAMILIES:
                    target = reg.get(p[1])
                    key = self._constant(code, p[2]) if op.endswith("PD") else reg.get(p[2])
                    if isinstance(target, NativeClass):
                        target = interp.contextual_native_member(target, key, this)
                    value = self._change(op[:-2], interp.read_member(target, key), reg.get(p[3]) if len(p) > 3 else None)
                    interp.set_member(target, key, value)
                    if p[0]:
                        reg[p[0]] = value
                elif op.endswith("P") and op[:-1] in _FAMILIES:
                    prop = reg.get(p[1])
                    value = self._change(op[:-1], self._get_property(prop, this),
                                         reg.get(p[2]) if len(p) > 2 else None)
                    self._set_property(prop, value, this)
                    if p[0]:
                        reg[p[0]] = value
                elif op == "GETP":
                    reg[p[0]] = self._get_property(reg.get(p[1]), this)
                elif op == "SETP":
                    self._set_property(reg.get(p[0]), reg.get(p[1]), this)
                elif op in _GET:
                    target = reg.get(p[1])
                    direct = op in ("GPD", "GPDS", "TYPEOFD", "DELD")
                    key = self._constant(code, p[2]) if direct else reg.get(p[2])
                    if isinstance(target, NativeClass):
                        target = interp.contextual_native_member(target, key, this)
                    if op.startswith("DEL"):
                        reg[p[0]] = interp.delete_member(target, key)
                    elif op.startswith("TYPEOF"):
                        reg[p[0]] = interp.typeof_member(target, key)
                    else:
                        reg[p[0]] = interp.read_member(target, key, ignore_property=op in ("GPDS", "GPIS"))
                elif op in _SET:
                    key = self._constant(code, p[1]) if op.startswith("SPD") else reg.get(p[1])
                    target = reg.get(p[0])
                    if isinstance(target, NativeClass):
                        target = interp.contextual_native_member(target, key, this)
                    interp.set_member(target, key, reg.get(p[2]), ignore_property=op in ("SPDS", "SPIS"))
                elif op in _CALL:
                    exposed = True
                    target = reg.get(p[1])
                    member = op in ("CALLD", "CALLI")
                    forwarded = self._args(p[3:] if member else p[2:], reg, args, code.rest)
                    if member:
                        key = self._constant(code, p[2]) if op == "CALLD" else reg.get(p[2])
                        if isinstance(target, BoundMethod) and isinstance(target.func, _BytecodeClass):
                            fn = target.func.lookup(key, target.this)
                        else:
                            fn, target = interp.read_callable_member(target, key, this)
                    else:
                        fn = target
                        target = this
                    if op == "NEW":
                        value = interp.construct(fn, forwarded)
                    elif hasattr(fn, "call"):
                        value = interp.call_function(fn, target, forwarded, result_required=bool(p[0]))
                    else:
                        raise TjsRuntimeError("TJS2 bytecode called a non-function in " + code.name)
                    # Native-class registration leaves the destination register intact.
                    if p[0] and (op == "NEW" or not isinstance(getattr(fn, "func", fn), NativeClass)):
                        reg[p[0]] = value
                elif op == "GLOBAL":
                    reg[p[0]] = interp.globals
                elif op == "ADDCI":
                    instance = reg.get(p[0])
                    if isinstance(instance, TjsObject):
                        if instance.class_names is None:
                            instance.class_names = []
                        instance.class_names.append(to_str(reg.get(p[1])))
                elif op == "REGMEMBER":
                    for name, index in code.members.items():
                        this.set(name, self.member(index, this))
                elif op == "CHGTHIS":
                    reg[p[0]] = interp.change_this(reg.get(p[0]), reg.get(p[1]))
                elif op == "CHKINS":
                    reg[p[0]] = interp.binop("T_INSTANCEOF", reg.get(p[0]), reg.get(p[1]))
                elif op == "INV":
                    reg[p[0]] = interp.invalidate(reg.get(p[0]))
                elif op == "CHKINV":
                    value = reg.get(p[0])
                    reg[p[0]] = int(value is not NULL and not getattr(value, "invalid", False))
                elif op == "SRV":
                    returned = reg.get(p[0])
            except BytecodeError:
                raise
            except Exception as error:
                if not handlers:
                    raise
                following, receiver = handlers.pop()
                if receiver:
                    if isinstance(error, _Throw):
                        reg[receiver] = error.value
                    else:
                        obj = TjsObject()
                        obj.set("message", str(error))
                        obj.set("name", type(error).__name__)
                        reg[receiver] = obj
            pc = following
        raise BytecodeError("TJS2 bytecode exited without a return in " + code.name)


_VM_CHANGE = _VM._change
_VM_CONSTANT = _VM._constant


def is_bytecode(raw):
    return isinstance(raw, bytes) and raw.startswith(b"TJS2")


def execute_bytecode(raw, interpreter, filename, context=None):
    try:
        reader = _Reader(raw)
        if bytes(reader.read(8)) != b"TJS2100\0" or reader.int() != len(raw):
            raise BytecodeError("Invalid or unsupported TJS2 bytecode header")
        pools = _constant_pools(reader.chunk(b"DATA"))
        top, objects = _objects(reader.chunk(b"OBJS"), pools)
        reader.end()
        if top >= 0:
            return _VM(interpreter, objects, filename).run(top, context if context is not None else interpreter.globals, [])
    except BytecodeError as error:
        raise BytecodeError("%s: %s" % (filename, error)) from error
