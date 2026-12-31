"""Optional C/WASM dispatch for effect-free TJS2 bytecode instructions."""

from struct import Struct


_MAGIC = 0x314D5654
_PACKET_LIMIT = 4 * 1024 * 1024
_MIN_RUN = 24
_MIN_WEB_RUN = 128
_HEADER = Struct("<8I")
_INSTRUCTION = Struct("<4I")
_SLOT = Struct("<QII")
_REAL = Struct("<d")
_BITS = Struct("<Q")
_SIGN = 1 << 63
_MASK = (1 << 64) - 1
_CHANGED = 1 << 31
_ABSENT, _VOID, _INTEGER, _BOOLEAN, _FLOAT, _OPAQUE = range(6)
_HOST, _RETURNED, _LIMIT, _FELL_OFF = range(1, 5)
_MISSING = object()
_RESULT = object()
_OPS = {name: index for index, name in enumerate(
    "HOST NOP CP CL TT TF CEQ CDEQ CLT CGT SETF SETNF LNOT NF JF JNF JMP INC DEC "
    "LOR LAND BOR BXOR BAND SAR SAL SR ADD SUB MOD DIV IDIV MUL BNOT NUM CHS INT REAL CHKINV RET".split())}
_NO_ARGS = {"NOP", "DEBUGGER", "RET", "NF"}
_JUMPS = {"JF", "JNF", "JMP"}
_POSSIBLE_OPS = _OPS.keys() | _NO_ARGS | {"CONST", "SRV"}
_TWO_REGS = {"CP", "CEQ", "CDEQ", "CLT", "CGT", "LOR", "LAND", "BOR", "BXOR", "BAND", "SAR", "SAL", "SR",
             "ADD", "SUB", "MOD", "DIV", "IDIV", "MUL"}


def _encoded(value):
    if value is _MISSING:
        return 0, _ABSENT
    if value is None:
        return 0, _VOID
    if type(value) is bool:
        return int(value), _BOOLEAN
    if type(value) is int and -_SIGN <= value < _SIGN:
        return value & _MASK, _INTEGER
    if type(value) is float:
        return _BITS.unpack(_REAL.pack(value))[0], _FLOAT
    return 0, _OPAQUE


def _possible_run(operations, minimum):
    # This pass only rules out groups too short for a slice. The full plan
    # checks constant types, transfers of control, and exact entry points.
    first = 0
    run = 0
    previous = -1
    for pc, (op, args, following) in operations.items():
        if pc <= previous:
            return True
        previous = pc
        if op in _POSSIBLE_OPS:
            run += 1
            if run >= minimum:
                return True
            if op in _JUMPS:
                target = pc + args[0]
                if target not in operations or first <= target <= pc:
                    return True
        else:
            first = following
            run = 0
    return False


def _has_numeric_cycle(template, end):
    count = (end - _HEADER.size) // _INSTRUCTION.size
    jump = _OPS["JMP"]
    branch = (_OPS["JF"], _OPS["JNF"])
    ret = _OPS["RET"]
    # Include acyclic forward edges when checking whether the target of an
    # apparent backward loop can reach its jump again. STOP and RET end paths.
    indegree = [0] * (count + 1)
    for index in range(count):
        kind, target, _, _ = _INSTRUCTION.unpack_from(template, _HEADER.size + index * _INSTRUCTION.size)
        if kind != jump and kind != ret and kind:
            indegree[index + 1] += 1
        if kind == jump or kind in branch:
            indegree[target] += 1
    ready = [index for index, degree in enumerate(indegree) if degree == 0]
    for index in ready:
        if index == count:
            continue
        kind, target, _, _ = _INSTRUCTION.unpack_from(template, _HEADER.size + index * _INSTRUCTION.size)
        if kind != jump and kind != ret and kind:
            following = index + 1
            indegree[following] -= 1
            if not indegree[following]:
                ready.append(following)
        if kind == jump or kind in branch:
            indegree[target] -= 1
            if not indegree[target]:
                ready.append(target)
    return len(ready) != count + 1


class VMPlan:
    def __init__(self, operations, pool, *, web=False):
        self.template = None
        if _HEADER.size + _INSTRUCTION.size * len(operations) + _SLOT.size > _PACKET_LIMIT:
            return
        self.minimum = _MIN_WEB_RUN if web else _MIN_RUN
        if not _possible_run(operations, self.minimum):
            self.starts = set()
            return
        self.addresses = tuple(operations)
        self.indices = {pc: index for index, pc in enumerate(self.addresses)}
        slots = {_RESULT: 0}
        constants = {}
        records = []

        def slot(key):
            return slots.setdefault(key, len(slots))

        for pc, (op, args, _) in operations.items():
            kind = a = b = 0
            if op in _NO_ARGS:
                kind = _OPS.get(op, _OPS["NOP"])
            elif op in _JUMPS:
                kind = _OPS[op]
                a = self.indices[pc + args[0]]
            elif op == "SRV":
                kind = _OPS["CP"]
                a, b = 0, slot(args[0])
            elif op == "CONST":
                index = args[1]
                if 0 <= index < len(pool) and _encoded(pool[index])[1] != _OPAQUE:
                    kind = _OPS["CP"]
                    a, b = slot(args[0]), slot((index,))
                    constants[b] = pool[index]
            elif op in _OPS:
                kind = _OPS[op]
                a = slot(args[0])
                b = slot(args[1]) if op in _TWO_REGS else a
            records.append((kind, a, b, 0))

        # Avoid packing registers for short or host-heavy code. A back edge in a
        # pure run also qualifies, even when one loop iteration is short.
        starts = set()
        loop_ends = {}
        last_host = -1
        for index, (kind, target, _, _) in enumerate(records):
            if not kind:
                last_host = index
            elif kind in (_OPS["JF"], _OPS["JNF"], _OPS["JMP"]) and last_host < target <= index:
                loop_ends[target] = index
        loop_end = -1
        for index, address in enumerate(self.addresses):
            loop_end = max(loop_end, loop_ends.get(index, -1))
            if index <= loop_end:
                starts.add(address)
        run, reaches_loop = 0, False
        long_run = False
        for index in range(len(records) - 1, -1, -1):
            kind = records[index][0]
            address = self.addresses[index]
            if kind in (0, _OPS["RET"], _OPS["JMP"]):
                run, reaches_loop = 0, False
            run = run + 1 if kind else 0
            reaches_loop = reaches_loop or address in starts
            long_run = long_run or run >= self.minimum
            if reaches_loop or run >= self.minimum:
                starts.add(address)
        self.starts = starts

        size = _HEADER.size + _INSTRUCTION.size * len(records) + _SLOT.size * len(slots)
        if not starts or size > _PACKET_LIMIT:
            return
        self.short_numeric_runs = not web and not long_run
        self._prefer_host = None
        self.slot_keys = tuple(slots)
        self.constants = constants
        self.returns = {i + 1 for i, (kind, _, _, _) in enumerate(records) if kind == _OPS["RET"]}
        self.slot_offset = _HEADER.size + _INSTRUCTION.size * len(records)
        data = bytearray(size)
        _HEADER.pack_into(data, 0, _MAGIC, len(records), len(slots), 0, 0, 0, 0, 0)
        for i, record in enumerate(records):
            _INSTRUCTION.pack_into(data, _HEADER.size + i * _INSTRUCTION.size, *record)
        self.template = bytes(data)

    @property
    def prefer_host(self):
        if self._prefer_host is None:
            try:
                self._prefer_host = self.short_numeric_runs and not _has_numeric_cycle(self.template, self.slot_offset)
            except (MemoryError, OverflowError):
                self._prefer_host = False
        return self._prefer_host

    def run(self, runner, pc, flag, budget, registers, returned):
        """Return the checkpoint after the native slice, or None on transport failure."""
        try:
            packet = bytearray(self.template)
            count = len(self.addresses)
            slots = len(self.slot_keys)
            _HEADER.pack_into(packet, 0, _MAGIC, count, slots, self.indices[pc], int(flag), budget, 0, 0)
            originals = [returned]
            originals.extend(registers.get(key, _MISSING) if type(key) is int else self.constants[i]
                             for i, key in enumerate(self.slot_keys[1:], 1))
            for i, value in enumerate(originals):
                bits, tag = _encoded(value)
                _SLOT.pack_into(packet, self.slot_offset + i * _SLOT.size, bits, tag, i)
            if not runner(packet) or len(packet) != len(self.template):
                return None
            magic, n, m, following, next_flag, limit, steps, status = _HEADER.unpack_from(packet)
            if ((magic, n, m, limit) != (_MAGIC, count, slots, budget) or following > count
                    or next_flag > 1 or steps > budget or status not in (_HOST, _RETURNED, _LIMIT, _FELL_OFF)
                    or (status in (_HOST, _LIMIT) and following >= count)
                    or (status == _LIMIT and steps != budget)
                    or (status == _FELL_OFF and following != count)
                    or (status == _RETURNED and (not steps or following not in self.returns))
                    or (not steps and (following != self.indices[pc] or next_flag != flag))):
                return None

            changes = []
            insertions = []
            boxed = {}
            for i, key in enumerate(self.slot_keys):
                bits, metadata, origin = _SLOT.unpack_from(packet, self.slot_offset + i * _SLOT.size)
                if not metadata & _CHANGED:
                    continue
                tag, insertion = metadata & 255, (metadata & ~_CHANGED) >> 8
                if tag >= _OPAQUE or (i in self.constants) or origin >= slots + steps or insertion > steps:
                    return None
                if tag == _ABSENT:
                    value = _MISSING
                elif tag == _VOID:
                    value = None
                elif origin < slots:
                    value = originals[origin]
                    if _encoded(value) != (bits, tag):
                        return None
                elif origin in boxed:
                    value, packed = boxed[origin]
                    if (bits, tag) != packed:
                        return None
                else:
                    if tag == _INTEGER:
                        value = bits - (_MASK + 1) if bits & _SIGN else bits
                    elif tag == _BOOLEAN:
                        value = bool(bits)
                    else:
                        value = _REAL.unpack(_BITS.pack(bits))[0]
                    boxed[origin] = (value, (bits, tag))
                if i == 0:
                    returned = value
                elif insertion:
                    insertions.append((insertion, key, value))
                else:
                    changes.append((key, value))
            if len(changes) + len(insertions) > steps:
                return None
            insertions.sort()
        except (MemoryError, OSError, OverflowError, RuntimeError, ValueError):
            return None

        for key, value in changes:
            if value is _MISSING:
                registers.pop(key, None)
            else:
                registers[key] = value
        for _, key, value in insertions:
            registers.pop(key, None)
            registers[key] = value
        next_pc = self.addresses[following] if following < count else None
        return next_pc, bool(next_flag), steps, status, returned
