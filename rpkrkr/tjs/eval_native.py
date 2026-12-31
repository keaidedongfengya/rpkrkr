"""Compile host-independent numeric loops for the shared C/WASM evaluator."""

from math import isfinite
import sys
from struct import Struct

from . import parser as ast
from .native_accel import eval_packet_runner, is_web


(_HALT, _PUSH, _LOAD, _WRITE_VAR, _WRITE_REG, _POP, _META,
 _JUMP, _BRANCH, _RESET, _GUARD, _BINARY, _UNARY, _INCREMENT, _SWAP) = range(15)
_INT, _BOOL, _WRITTEN, _REAL = 1, 2, 4, 8
_HEADER = Struct("<10I")
_CELL = Struct("<qIII")
_OP = Struct("<4I")
_DOUBLE = Struct("<d")
_SIGNED = Struct("<q")
_MAGIC = 0x33455654
_MAX_CELLS = 256
_MAX_STEPS = 2_000_000
_MAX_INSTRUCTIONS = 2048
_INT_MIN, _INT_MAX = -(1 << 63), (1 << 63) - 1
_LOOPS = frozenset((ast.While, ast.DoWhile, ast.For))
_TAGS = {int: _INT, bool: _BOOL, float: _REAL}
_UNUSED_REGISTER = object()
_REGISTER_SCALARS = (type(None), int, bool, float, str, bytes)
_BINARY_OPERATORS = {
    "T_PLUS": 0, "T_MINUS": 1, "T_ASTERISK": 2, "T_IDIV": 3, "T_BACKSLASH": 3,
    "T_PERCENT": 4, "T_AMPERSAND": 5, "T_VERTLINE": 6, "T_CHEVRON": 7,
    "T_LARITHSHIFT": 8, "T_RARITHSHIFT": 9, "T_RBITSHIFT": 10,
    "T_EQUALEQUAL": 11, "T_NOTEQUAL": 12,
    "T_LT": 13, "T_GT": 14, "T_LTOREQUAL": 15, "T_GTOREQUAL": 16,
    "T_DISCEQUAL": 17, "T_DISCNOTEQUAL": 18, "T_SLASH": 19,
}
_UNARY_OPERATORS = {"T_UMINUS": 0, "T_MINUS": 0, "T_UPLUS": 1, "T_PLUS": 1,
                    "T_TILDE": 2, "T_EXCRAMATION": 3}
_INCREMENTS = {"T_INCREMENT": 0, "T_DECREMENT": 1, "T_POSTINCREMENT": 2, "T_POSTDECREMENT": 3}
_LOGICAL = frozenset(("T_LOGICALAND", "T_LOGICALOR"))
_ORDERED = frozenset(("T_LT", "T_GT", "T_LTOREQUAL", "T_GTOREQUAL"))


class _Unsupported(Exception):
    pass


def _bits(value):
    return _SIGNED.unpack(_DOUBLE.pack(value))[0] if type(value) is float else value


def _supported(value):
    kind = type(value)
    return isfinite(value) if kind is float else kind in (int, bool) and _INT_MIN <= value <= _INT_MAX


class _Loop:
    __slots__ = ("breaks", "continues")

    def __init__(self):
        self.breaks = []
        self.continues = []


class _Compiler:
    def __init__(self, interpreter, scope):
        from . import interp as language

        self.language = language
        self.global_scope = interpreter.global_scope
        self.scope = scope
        self.layers = []
        self.bindings = []
        self.locations = {}
        self.literals = {}
        self.checked_scopes = set()
        self.scope_snapshot = []
        self.ops = []
        self.loop_count = 0
        self.cursor = 0
        self.reg_count = 0

    def emit(self, op, a=0, b=0, c=0):
        if len(self.ops) >= _MAX_INSTRUCTIONS:
            raise _Unsupported
        self.ops.append((op, a, b, c))
        return len(self.ops) - 1

    def patch(self, index, target):
        self.ops[index] = (self.ops[index][0], target, 0, 0)

    def new_slot(self, owner=None, name=None, value=None):
        index = len(self.bindings)
        if index == _MAX_CELLS:
            raise _Unsupported
        self.bindings.append((owner, name, value))
        return index

    def binding(self, name):
        if type(name) is not str:
            raise _Unsupported
        local = True
        for layer in reversed(self.layers):
            if name in layer:
                return layer[name], local
            local = local and "__args" not in layer
        for scope, variables in self.scope_chain():
            local = local and scope is not self.global_scope and not scope.export
            if name in variables:
                key = (id(variables), name)
                if key not in self.locations:
                    value = variables[name]
                    if not _supported(value):
                        raise _Unsupported
                    self.locations[key] = self.new_slot(variables, name, value)
                return self.locations[key], local
            if scope.this_obj is not None:
                raise _Unsupported
            local = local and "__args" not in variables
        raise _Unsupported

    def scope_chain(self):
        scope = self.scope
        for _ in range(_MAX_CELLS):
            if scope is None:
                return
            if (type(scope) is not self.language.Scope or type(scope.vars) is not dict
                    or type(scope.export) is not bool):
                raise _Unsupported
            table = scope.vars
            if id(table) not in self.checked_scopes:
                if any(type(key) is not str for key in table):
                    raise _Unsupported
                self.checked_scopes.add(id(table))
            if all(scope is not checked[0] for checked in self.scope_snapshot):
                self.scope_snapshot.append((scope, table, scope.export, scope.this_obj, scope.parent))
            yield scope, table
            scope = scope.parent
        raise _Unsupported

    def scopes_unchanged(self):
        if any(scope.vars is not table or scope.export is not export or scope.this_obj is not receiver
               or scope.parent is not parent or any(type(key) is not str for key in table)
               for scope, table, export, receiver, parent in self.scope_snapshot):
            return False
        return True

    def target(self, node):
        if type(node) is not ast.Ident:
            raise _Unsupported
        return self.binding(node.name)

    def store(self, register=0):
        if not register:
            self.cursor += 1
            register = self.cursor
            self.reg_count = max(self.reg_count, register)
            if self.reg_count > _MAX_CELLS:
                raise _Unsupported
        self.emit(_WRITE_REG, register - 1)
        return register

    def push_number(self, node):
        kind = type(node.value)
        if kind not in _TAGS or kind is float and not isfinite(node.value):
            raise _Unsupported
        if kind is float:
            # eval_num returns the float held by the AST. LOAD keeps its
            # original Python identity when the result is boxed.
            literal = id(node.value)
            key = (id(self.literals), literal)
            if key not in self.locations:
                self.literals[literal] = node.value
                self.locations[key] = self.new_slot(self.literals, literal, node.value)
            self.emit(_LOAD, self.locations[key])
            return
        value = _bits(node.value) & ((1 << 64) - 1)
        self.emit(_PUSH, _TAGS[kind], value & 0xFFFFFFFF, value >> 32)

    def logical(self, op, emit_right):
        is_or = op == "T_LOGICALOR"
        if is_or:
            self.emit(_UNARY, 3)
        short_circuit = self.emit(_BRANCH)
        emit_right()
        self.emit(_UNARY, 3)
        self.emit(_UNARY, 3)
        done = self.emit(_JUMP)
        self.patch(short_circuit, len(self.ops))
        self.emit(_PUSH, _INT, int(is_or))
        self.patch(done, len(self.ops))

    def bare_constant(self, node):
        node_type = type(node)
        if node_type is ast.Num:
            self.push_number(node)
        elif node_type is ast.UnOp:
            self.bare_constant(node.operand)
            self.emit(_UNARY, _UNARY_OPERATORS[node.op])
        elif node_type is ast.BinOp:
            self.bare_constant(node.left)
            if node.op in _LOGICAL:
                self.logical(node.op, lambda: self.bare_constant(node.right))
            else:
                self.bare_constant(node.right)
                self.emit(_BINARY, _BINARY_OPERATORS[node.op])
        elif node_type is ast.Comma:
            self.bare_constant(node.left)
            self.emit(_POP)
            self.bare_constant(node.right)
        else:
            raise _Unsupported

    def constant(self, node):
        kind = type(node)
        if kind is ast.BinOp:
            if type(node.op) is not str:
                raise _Unsupported
            return (node.op in self.language._FOLDABLE_BINARY
                    and self.constant(node.left) and self.constant(node.right))
        if kind is ast.UnOp:
            if type(node.op) is not str:
                raise _Unsupported
            return node.op in self.language._FOLDABLE_UNARY and self.constant(node.operand)
        if kind is ast.Comma:
            return self.constant(node.left) and self.constant(node.right)
        return kind in (ast.Num, ast.Str, ast.Null)

    def expression(self, node, required=True, condition=False):
        node_type = type(node)
        if node_type is ast.Num:
            self.push_number(node)
            return self.store() if required else 0
        if node_type is ast.Ident:
            slot, local = self.binding(node.name)
            self.emit(_LOAD, slot)
            return 0 if local else self.store()
        if node_type in (ast.BinOp, ast.UnOp, ast.Assign) and type(node.op) is not str:
            raise _Unsupported
        if node_type in (ast.BinOp, ast.UnOp, ast.Comma) and self.constant(node):
            self.bare_constant(node)
            return self.store() if required else 0
        if node_type is ast.BinOp:
            if node.op in _LOGICAL:
                register = self.expression(node.left, condition=True)
                self.logical(node.op, lambda: self.expression(node.right, condition=True))
                return 0 if condition else self.store(register)
            op = _BINARY_OPERATORS[node.op]
            sets_flag = condition and node.op in self.language._COMPARISONS
            register = self.expression(node.left)
            if not register and not sets_flag:
                register = self.store()
            self.expression(node.right)
            self.emit(_BINARY, op)
            return 0 if sets_flag else self.store(register)
        if node_type is ast.UnOp:
            if node.op in _INCREMENTS:
                slot, local = self.target(node.operand)
                flags = _INCREMENTS[node.op]
                self.emit(_INCREMENT, slot, flags)
                return self.store() if required and (flags & 2 or not local) else 0
            op = _UNARY_OPERATORS[node.op]
            logical_not = node.op == "T_EXCRAMATION"
            register = self.expression(node.operand, required or not logical_not, condition and logical_not)
            self.emit(_UNARY, op)
            return 0 if logical_not and condition else self.store(register)
        if node_type is ast.Assign:
            register = self.expression(node.value)
            slot, local = self.target(node.target)
            if node.op == "T_EQUAL":
                self.emit(_WRITE_VAR, slot)
                return register
            op = _BINARY_OPERATORS[self.language._COMPOUND_ASSIGNMENTS[node.op]]
            self.emit(_LOAD, slot)
            self.emit(_SWAP)
            self.emit(_BINARY, op)
            self.emit(_WRITE_VAR, slot)
            return self.store() if required and not local else 0
        if node_type is ast.Comma:
            self.expression(node.left, required=False)
            self.emit(_POP)
            return self.expression(node.right, required, condition)
        if node_type is ast.Cond:
            skipped = self.condition_operand(node.cond)
            cursor = self.cursor
            register = self.expression(node.then, required, condition)
            then = self.cursor + 1, register
            done = self.emit(_JUMP)
            self.patch(skipped, len(self.ops))
            self.cursor = cursor
            result = self.expression(node.otherwise, required, condition)
            otherwise = self.cursor + 1, result
            self.patch(done, len(self.ops))
            end, register = self.language._NATIVE_JOIN_BRANCH_LAYOUTS(then, otherwise, required, condition)
            self.cursor = end - 1
            self.reg_count = max(self.reg_count, self.cursor)
            if self.reg_count > _MAX_CELLS:
                raise _Unsupported
            return self.store(register) if register else 0
        raise _Unsupported

    def evaluate(self, node, *, required=True, condition=False):
        self.cursor = 0
        register = self.expression(node, required, condition)
        self.emit(_META, self.cursor, register)

    def discard(self, node):
        self.evaluate(node, required=False)
        self.emit(_POP)

    def condition(self, node):
        self.evaluate(node, condition=True)
        return self.emit(_BRANCH)

    def condition_operand(self, node):
        self.expression(node, condition=True)
        return self.emit(_BRANCH)

    def declaration(self, node):
        variables = self.layers[-1]
        for name, value in _declarations(node):
            self.evaluate(value)
            if name not in variables:
                variables[name] = self.new_slot()
            self.emit(_WRITE_VAR, variables[name])
            self.emit(_POP)

    def statement(self, node, loop):
        kind = type(node)
        if kind is ast.Block:
            if type(node.stmts) not in (list, tuple):
                raise _Unsupported
            self.layers.append({})
            for child in node.stmts:
                if type(child) is ast.VarDecl:
                    self.declaration(child)
                else:
                    self.statement(child, loop)
            self.layers.pop()
        elif kind is ast.ExprStmt:
            self.discard(node.expr)
        elif kind is ast.If:
            skipped = self.condition(node.cond)
            self.statement(node.then, loop)
            if node.otherwise is None:
                self.patch(skipped, len(self.ops))
            else:
                done = self.emit(_JUMP)
                self.patch(skipped, len(self.ops))
                self.statement(node.otherwise, loop)
                self.patch(done, len(self.ops))
        elif kind in _LOOPS:
            self.loop(node, loop)
        elif kind is ast.Break and loop is not None:
            loop.breaks.append(self.emit(_JUMP))
        elif kind is ast.Continue and loop is not None:
            loop.continues.append(self.emit(_JUMP))
        else:
            raise _Unsupported

    def loop(self, node, outer=None):
        kind = type(node)
        if kind is ast.For:
            self.layers.append({})
            if type(node.init) is ast.VarDecl:
                self.declaration(node.init)
            elif node.init is not None:
                self.statement(node.init, outer)
        slot = self.loop_count
        self.loop_count += 1
        if self.loop_count > _MAX_CELLS:
            raise _Unsupported
        self.emit(_RESET, slot)
        start = len(self.ops)
        exit_condition = None
        if kind is not ast.DoWhile and node.cond is not None:
            exit_condition = self.condition(node.cond)
        if kind is ast.While and node.cond is None:
            raise _Unsupported
        self.emit(_GUARD, slot)
        loop = _Loop()
        self.statement(node.body, loop)
        continue_at = start if kind is ast.While else len(self.ops)
        if kind is ast.For:
            if node.step is not None:
                self.discard(node.step)
            self.layers.pop()
        elif kind is ast.DoWhile:
            exit_condition = self.condition(node.cond)
        self.emit(_JUMP, start)

        end = len(self.ops)
        if exit_condition is not None:
            self.patch(exit_condition, end)
        for index in loop.breaks:
            self.patch(index, end)
        for index in loop.continues:
            self.patch(index, continue_at)

    def packet(self):
        self.emit(_HALT)
        variables = len(self.bindings)
        prefix = _HEADER.size + _CELL.size * (variables + self.reg_count)
        code = b"".join(_OP.pack(*op) for op in self.ops)
        packet = bytearray(prefix + len(code))
        packet[prefix:] = code
        _HEADER.pack_into(packet, 0, _MAGIC, len(self.ops), variables, self.reg_count,
                          self.loop_count, 0, 0, 0, 0, 0)
        for i, (owner, _, value) in enumerate(self.bindings):
            if owner is not None:
                _CELL.pack_into(packet, _HEADER.size + _CELL.size * i,
                                _bits(value), _TAGS[type(value)], i + 1, 0)
        return packet, code

    def result(self, packet, code):
        variables = len(self.bindings)
        prefix = _HEADER.size + _CELL.size * (variables + self.reg_count)
        if len(packet) != prefix + len(code) or packet[prefix:] != code:
            return None
        fields = _HEADER.unpack_from(packet)
        if fields[:6] != (_MAGIC, len(self.ops), variables, self.reg_count, self.loop_count, 1):
            return None
        next_register, register, steps, has_expression = fields[6:]
        if (not 0 <= next_register <= self.reg_count or not 0 <= register <= self.reg_count
                or not 0 < steps <= _MAX_STEPS or has_expression not in (0, 1)
                or not has_expression and (next_register or register)):
            return None

        changes = []
        registers = []
        values = {i + 1: value for i, (owner, _, value) in enumerate(self.bindings) if owner is not None}
        writes = set()
        for index, (bits, tag, origin, first_write) in enumerate(
                _CELL.iter_unpack(memoryview(packet)[_HEADER.size:prefix])):
            owner, name, old = self.bindings[index] if index < variables else (None, None, None)
            if owner is not None and owner.get(name) is not old:
                return None
            if not tag & _WRITTEN:
                expected = ((_bits(old), _TAGS[type(old)], index + 1)
                            if owner is not None else (0, 0, 0))
                if (bits, tag, origin) != expected or first_write:
                    return None
                continue
            if owner is self.literals:
                return None
            kind = tag ^ _WRITTEN
            if (kind not in (_INT, _BOOL, _REAL) or kind == _BOOL and bits not in (0, 1)
                    or not 0 < first_write <= steps or first_write in writes):
                return None
            writes.add(first_write)
            if kind == _REAL:
                value = _DOUBLE.unpack(_SIGNED.pack(bits))[0]
                if not isfinite(value):
                    return None
            else:
                value = bool(bits) if kind == _BOOL else bits
            if not 0 < origin <= variables + steps:
                return None
            if origin in values:
                original = values[origin]
                if type(original) is not type(value) or _bits(original) != bits:
                    return None
                value = original
            elif origin <= variables:
                return None
            else:
                values[origin] = value
            if owner is not None:
                changes.append((owner, name, value))
            elif index >= variables:
                registers.append((first_write, index - variables, value))
        if not has_expression and registers:
            return None
        return changes, sorted(registers), next_register, register, has_expression


def _declarations(node):
    if type(node.items) not in (list, tuple):
        raise _Unsupported
    for item in node.items:
        if type(item) is not tuple or len(item) != 2 or type(item[0]) is not str:
            raise _Unsupported
        yield item


def _simple_value(node, compiler, initials):
    if type(node) is ast.Num:
        value = node.value
    elif type(node) is ast.Ident and type(node.name) is str:
        if node.name in initials:
            return initials[node.name]
        for scope, variables in compiler.scope_chain():
            if node.name in variables:
                value = variables[node.name]
                break
            if scope.this_obj is not None:
                return None
        else:
            return None
    else:
        return None
    return value if type(value) in (int, bool) and _INT_MIN <= value <= _INT_MAX else None


def _short_trip(node, compiler):
    test = node.cond
    if type(test) is not ast.BinOp or type(test.op) is not str or test.op not in _ORDERED:
        return False
    initials = {}
    if type(node) is ast.For:
        if type(node.init) is ast.VarDecl:
            for name, value in _declarations(node.init):
                initials[name] = _simple_value(value, compiler, initials)
        elif node.init is not None:
            return False
    left = _simple_value(test.left, compiler, initials)
    right = _simple_value(test.right, compiler, initials)
    if left is None or right is None:
        return False
    distance = right - left if test.op in ("T_LT", "T_LTOREQUAL") else left - right
    return distance < (32 if is_web() else 8)


def run_control(interpreter, node, scope):
    """Run a typed loop and publish its canonical Python state at completion."""
    if (type(node) not in _LOOPS or interpreter._trace_stack
            or sys.gettrace() is not None or sys.getprofile() is not None):
        return False
    runner = eval_packet_runner()
    if runner is None:
        return False
    try:
        compiler = _Compiler(interpreter, scope)
        frame = interpreter._source_frame
        if (type(frame) is not compiler.language._SourceFrame or frame.evaluating is not False
                or type(frame.values) is not dict or type(frame.base) is not int
                or any(type(key) is not int for key in frame.values) or _short_trip(node, compiler)):
            return False
        base = frame.base
        compiler.loop(node)
        if not interpreter._native_loop_compatible():
            return False
        values = frame.values
        cursor, prior_result = frame.next_register, frame.result
        if type(cursor) is not int or type(prior_result) is not int:
            return False
        offsets = range(base, base + compiler.reg_count)
        previous = tuple(values.get(key, _UNUSED_REGISTER) for key in offsets)
        # Python drops a replaced register value at its first write. C
        # publishes only at HALT, so keep observable releases on Python.
        if any(value is not _UNUSED_REGISTER and type(value) not in _REGISTER_SCALARS for value in previous):
            return False
        packet, code = compiler.packet()
        if not runner(packet):
            return False
        if (interpreter._source_frame is not frame or frame.values is not values
                or type(frame.base) is not int or frame.base != base or frame.evaluating is not False
                or frame.next_register is not cursor or frame.result is not prior_result
                or interpreter.global_scope is not compiler.global_scope or not compiler.scopes_unchanged()
                or any(type(key) is not int for key in values)
                or any(values.get(key, _UNUSED_REGISTER) is not old for key, old in zip(offsets, previous))):
            return False
        result = compiler.result(packet, code)
    except (_Unsupported, AttributeError, KeyError, MemoryError, OSError, RuntimeError):
        return False
    if result is None:
        return False
    changes, registers, next_register, register, has_expression = result
    for owner, name, value in changes:
        owner[name] = value
    for _, offset, value in registers:
        frame.values[base + offset] = value
    if has_expression:
        frame.next_register = base + next_register
        frame.result = base + register - 1 if register else 0
    return True
