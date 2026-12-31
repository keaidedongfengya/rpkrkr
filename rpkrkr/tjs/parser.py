# -*- coding: utf-8 -*-
r"""Recursive-descent parser for the TJS2 grammar.

Statement forms and operator precedence follow KiriKiri's tjs2/syntax/tjs.y.
"""

from functools import lru_cache

from .lexer import Lexer, TjsLexError

__all__ = [
    "TjsParseError",
    "parse",
    "parse_expression",
    "Node", "Num", "Str", "Regex", "Ident", "This", "Super", "Global", "Void",
    "BinOp", "UnOp", "Assign", "Cond", "Member", "Index", "Call", "New",
    "ArrayLit", "DictLit", "FuncExpr", "Comma",
    "ExprStmt", "VarDecl", "If", "While", "DoWhile", "For", "Break",
    "Continue", "Return", "Block", "FuncDecl", "ClassDecl", "PropertyDecl",
    "Switch", "Case", "Try", "Throw", "With", "Program",
]


class TjsParseError(Exception):
    def __init__(self, message, token=None, filename=""):
        self.message = message
        self.token = token
        self.filename = filename
        if token is not None:
            super().__init__("%s:%d:%d: %s（token=%s）" % (
                filename or "<tjs>", token.line, token.col, message, token.kind))
        else:
            super().__init__("%s: %s" % (filename or "<tjs>", message))


# ============================================================================
# AST node types.
# ============================================================================


class Node:
    __slots__ = ("line",)


class Num(Node):
    __slots__ = ("value",)
    def __init__(self, value):
        self.value = value
    def __repr__(self):
        return "Num(%r)" % (self.value,)


class Null(Node):
    __slots__ = ()


class Str(Node):
    __slots__ = ("value",)
    def __init__(self, value):
        self.value = value
    def __repr__(self):
        return "Str(%r)" % (self.value,)


class Regex(Node):
    __slots__ = ("pattern", "flags")
    def __init__(self, pattern, flags=""):
        self.pattern = pattern
        self.flags = flags
    def __repr__(self):
        return "Regex(%r, %r)" % (self.pattern, self.flags)


class Ident(Node):
    __slots__ = ("name",)
    def __init__(self, name):
        self.name = name
    def __repr__(self):
        return "Ident(%r)" % (self.name,)


class This(Node):
    __slots__ = ()
    def __repr__(self):
        return "This()"


class Super(Node):
    __slots__ = ()
    def __repr__(self):
        return "Super()"


class Global(Node):
    __slots__ = ()
    def __repr__(self):
        return "Global()"


class Void(Node):
    __slots__ = ()
    def __repr__(self):
        return "Void()"


class BinOp(Node):
    __slots__ = ("op", "left", "right")
    def __init__(self, op, left, right):
        self.op = op
        self.left = left
        self.right = right
    def __repr__(self):
        return "BinOp(%s, %r, %r)" % (self.op, self.left, self.right)


class UnOp(Node):
    __slots__ = ("op", "operand")
    def __init__(self, op, operand):
        self.op = op
        self.operand = operand
    def __repr__(self):
        return "UnOp(%s, %r)" % (self.op, self.operand)


class Assign(Node):
    __slots__ = ("op", "target", "value")
    def __init__(self, op, target, value):
        self.op = op
        self.target = target
        self.value = value
    def __repr__(self):
        return "Assign(%s, %r, %r)" % (self.op, self.target, self.value)


class Cond(Node):
    __slots__ = ("cond", "then", "otherwise")
    def __init__(self, cond, then, otherwise):
        self.cond = cond
        self.then = then
        self.otherwise = otherwise
    def __repr__(self):
        return "Cond(%r, %r, %r)" % (self.cond, self.then, self.otherwise)


class Member(Node):
    __slots__ = ("obj", "name")
    def __init__(self, obj, name):
        self.obj = obj
        self.name = name
    def __repr__(self):
        return "Member(%r, %r)" % (self.obj, self.name)


class Index(Node):
    __slots__ = ("obj", "index")
    def __init__(self, obj, index):
        self.obj = obj
        self.index = index
    def __repr__(self):
        return "Index(%r, %r)" % (self.obj, self.index)


class Call(Node):
    __slots__ = ("func", "args")
    def __init__(self, func, args):
        self.func = func
        self.args = args
    def __repr__(self):
        return "Call(%r, %r)" % (self.func, self.args)


class New(Node):
    __slots__ = ("func", "args")
    def __init__(self, func, args):
        self.func = func
        self.args = args
    def __repr__(self):
        return "New(%r, %r)" % (self.func, self.args)


class ArrayLit(Node):
    __slots__ = ("items",)
    def __init__(self, items):
        self.items = items
    def __repr__(self):
        return "ArrayLit(%r)" % (self.items,)


class DictLit(Node):
    __slots__ = ("items",)
    def __init__(self, items):
        self.items = items
    def __repr__(self):
        return "DictLit(%r)" % (self.items,)


class FuncExpr(Node):
    __slots__ = ("name", "args", "rest_arg", "body")
    def __init__(self, name, args, rest_arg, body):
        self.name = name
        self.args = args
        self.rest_arg = rest_arg
        self.body = body
    def __repr__(self):
        return "FuncExpr(%r, %r, %r)" % (self.name, self.args, self.rest_arg)


class Comma(Node):
    __slots__ = ("left", "right")
    def __init__(self, left, right):
        self.left = left
        self.right = right
    def __repr__(self):
        return "Comma(%r, %r)" % (self.left, self.right)


# Statement nodes.


class ExprStmt(Node):
    __slots__ = ("expr",)
    def __init__(self, expr):
        self.expr = expr
    def __repr__(self):
        return "ExprStmt(%r)" % (self.expr,)


class VarDecl(Node):
    __slots__ = ("kind", "items")
    def __init__(self, kind, items):
        self.kind = kind
        self.items = items
    def __repr__(self):
        return "VarDecl(%s, %r)" % (self.kind, self.items)


class If(Node):
    __slots__ = ("cond", "then", "otherwise")
    def __init__(self, cond, then, otherwise=None):
        self.cond = cond
        self.then = then
        self.otherwise = otherwise
    def __repr__(self):
        return "If(%r, %r, %r)" % (self.cond, self.then, self.otherwise)


class While(Node):
    __slots__ = ("cond", "body")
    def __init__(self, cond, body):
        self.cond = cond
        self.body = body
    def __repr__(self):
        return "While(%r, %r)" % (self.cond, self.body)


class DoWhile(Node):
    __slots__ = ("cond", "body")
    def __init__(self, cond, body):
        self.cond = cond
        self.body = body
    def __repr__(self):
        return "DoWhile(%r, %r)" % (self.cond, self.body)


class For(Node):
    __slots__ = ("init", "cond", "step", "body")
    def __init__(self, init, cond, step, body):
        self.init = init
        self.cond = cond
        self.step = step
        self.body = body
    def __repr__(self):
        return "For(%r, %r, %r, %r)" % (self.init, self.cond, self.step, self.body)


class Break(Node):
    __slots__ = ()
    def __repr__(self):
        return "Break()"


class Continue(Node):
    __slots__ = ()
    def __repr__(self):
        return "Continue()"


class Return(Node):
    __slots__ = ("value",)
    def __init__(self, value=None):
        self.value = value
    def __repr__(self):
        return "Return(%r)" % (self.value,)


class Block(Node):
    __slots__ = ("stmts", "filename")
    def __init__(self, stmts):
        self.stmts = stmts
    def __repr__(self):
        return "Block(%r)" % (self.stmts,)


class FuncDecl(Node):
    __slots__ = ("name", "args", "rest_arg", "body")
    def __init__(self, name, args, rest_arg, body):
        self.name = name
        self.args = args
        self.rest_arg = rest_arg
        self.body = body
    def __repr__(self):
        return "FuncDecl(%r, %r)" % (self.name, self.args)


class ClassDecl(Node):
    __slots__ = ("name", "bases", "body")
    def __init__(self, name, bases, body):
        self.name = name
        self.bases = bases
        self.body = body
    def __repr__(self):
        return "ClassDecl(%r, %r)" % (self.name, self.bases)


class PropertyDecl(Node):
    __slots__ = ("name", "getter", "setter", "setter_param")
    def __init__(self, name, getter, setter, setter_param):
        self.name = name
        self.getter = getter
        self.setter = setter
        self.setter_param = setter_param
    def __repr__(self):
        return "PropertyDecl(%r)" % (self.name,)


class Switch(Node):
    __slots__ = ("expr", "cases")
    def __init__(self, expr, cases):
        self.expr = expr
        self.cases = cases
    def __repr__(self):
        return "Switch(%r, %r)" % (self.expr, self.cases)


class Case(Node):
    __slots__ = ("value", "stmts")
    def __init__(self, value, stmts):
        self.value = value  # None marks the default branch.
        self.stmts = stmts
    def __repr__(self):
        return "Case(%r, %r)" % (self.value, self.stmts)


class Try(Node):
    __slots__ = ("body", "catch_name", "catch_body")
    def __init__(self, body, catch_name, catch_body):
        self.body = body
        self.catch_name = catch_name
        self.catch_body = catch_body
    def __repr__(self):
        return "Try(%r, %r, %r)" % (self.body, self.catch_name, self.catch_body)


class Throw(Node):
    __slots__ = ("expr",)
    def __init__(self, expr):
        self.expr = expr
    def __repr__(self):
        return "Throw(%r)" % (self.expr,)


class With(Node):
    __slots__ = ("expr", "body")
    def __init__(self, expr, body):
        self.expr = expr
        self.body = body
    def __repr__(self):
        return "With(%r, %r)" % (self.expr, self.body)


class Program(Node):
    __slots__ = ("stmts", "filename")
    def __init__(self, stmts):
        self.stmts = stmts
    def __repr__(self):
        return "Program(%r)" % (self.stmts,)


# ============================================================================
# Parser.
# ============================================================================

_ASSIGN_OPS = frozenset((
    "T_EQUAL", "T_AMPERSANDEQUAL", "T_VERTLINEEQUAL", "T_CHEVRONEQUAL",
    "T_MINUSEQUAL", "T_PLUSEQUAL", "T_PERCENTEQUAL", "T_SLASHEQUAL",
    "T_BACKSLASHEQUAL", "T_ASTERISKEQUAL", "T_LOGICALOREQUAL",
    "T_LOGICALANDEQUAL", "T_RARITHSHIFTEQUAL", "T_LARITHSHIFTEQUAL",
    "T_RBITSHIFTEQUAL", "T_SWAP",
))

_BINARY_PRECEDENCE = [
    ("T_LOGICALOR",),
    ("T_LOGICALAND",),
    ("T_VERTLINE",),
    ("T_CHEVRON",),
    ("T_AMPERSAND",),
    ("T_NOTEQUAL", "T_EQUALEQUAL", "T_DISCNOTEQUAL", "T_DISCEQUAL"),
    ("T_LT", "T_GT", "T_LTOREQUAL", "T_GTOREQUAL"),
    ("T_RARITHSHIFT", "T_LARITHSHIFT", "T_RBITSHIFT"),
    ("T_PLUS", "T_MINUS"),
    ("T_PERCENT", "T_SLASH", "T_BACKSLASH", "T_ASTERISK"),
]

_UNARY_OPS = frozenset((
    "T_EXCRAMATION", "T_TILDE", "T_DECREMENT", "T_INCREMENT",
    "T_INVALIDATE", "T_ISVALID", "T_DELETE", "T_TYPEOF",
    "T_SHARP", "T_DOLLAR", "T_PLUS", "T_MINUS",
    "T_AMPERSAND", "T_ASTERISK",
))

_TYPE_CONV = frozenset(("T_INT", "T_REAL", "T_STRING", "T_OCTET"))


class Parser:
    def __init__(self, tokens, filename="<tjs>"):
        self.tokens = tokens
        self.filename = filename
        self.pos = 0

    # Token handling.

    def peek(self, offset=0):
        i = self.pos + offset
        if i < len(self.tokens):
            return self.tokens[i]
        return self.tokens[-1]

    def at(self, kind):
        return self.peek().kind == kind

    def advance(self):
        tok = self.peek()
        if tok.kind != "T_EOF":
            self.pos += 1
        return tok

    def expect(self, kind):
        tok = self.peek()
        if tok.kind != kind:
            raise TjsParseError("期望 %s，实际 %s" % (kind, tok.kind), tok, self.filename)
        return self.advance()

    def accept(self, kind):
        if self.at(kind):
            return self.advance()
        return None

    def error(self, msg):
        raise TjsParseError(msg, self.peek(), self.filename)

    # Program parsing.

    def parse_program(self):
        first_line = self.peek().line
        stmts = []
        while not self.at("T_EOF"):
            stmts.append(self.parse_statement())
        program = Program(stmts)
        program.filename = self.filename
        program.line = first_line
        return program

    # Statement parsing.

    def parse_statement(self):
        kind = self.peek().kind

        if kind == "T_SEMICOLON":
            self.advance()
            return Block([])

        if kind == "T_LBRACE":
            return self.parse_block()

        if kind == "T_IF":
            return self.parse_if()

        if kind == "T_WHILE":
            return self.parse_while()

        if kind == "T_DO":
            return self.parse_do_while()

        if kind == "T_FOR":
            return self.parse_for()

        if kind == "T_BREAK":
            self.advance()
            self.expect("T_SEMICOLON")
            return Break()

        if kind == "T_CONTINUE":
            self.advance()
            self.expect("T_SEMICOLON")
            return Continue()

        if kind == "T_RETURN":
            self.advance()
            if self.at("T_SEMICOLON"):
                self.advance()
                return Return(None)
            value = self.parse_expr()
            self.expect("T_SEMICOLON")
            return Return(value)

        if kind in ("T_VAR", "T_CONST"):
            return self.parse_var_decl()

        if kind == "T_FUNCTION":
            return self.parse_func_decl()

        if kind == "T_CLASS":
            return self.parse_class_decl()

        if kind == "T_PROPERTY":
            return self.parse_property_decl()

        if kind == "T_SWITCH":
            return self.parse_switch()

        if kind == "T_WITH":
            return self.parse_with()

        if kind == "T_TRY":
            return self.parse_try()

        if kind == "T_THROW":
            self.advance()
            expr = self.parse_expr()
            self.expect("T_SEMICOLON")
            return Throw(expr)

        if kind == "T_DEBUGGER":
            self.advance()
            self.expect("T_SEMICOLON")
            return Block([])

        if kind == "T_CASE":
            # Return a case node for recovery outside a switch.
            return self.parse_case()

        if kind == "T_DEFAULT":
            self.advance()
            self.expect("T_COLON")
            return Case(None, [])

        expr = self.parse_expr()
        self.expect("T_SEMICOLON")
        return ExprStmt(expr)

    def parse_block(self):
        start = self.expect("T_LBRACE")
        stmts = []
        while not self.at("T_RBRACE") and not self.at("T_EOF"):
            stmts.append(self.parse_statement())
        self.expect("T_RBRACE")
        block = Block(stmts)
        block.filename = self.filename
        block.line = start.line
        return block

    def parse_if(self):
        self.expect("T_IF")
        self.expect("T_LPARENTHESIS")
        cond = self.parse_expr()
        self.expect("T_RPARENTHESIS")
        then = self.parse_statement()

        otherwise = None
        if self.at("T_ELSE"):
            self.advance()
            otherwise = self.parse_statement()

        return If(cond, then, otherwise)

    def parse_while(self):
        self.expect("T_WHILE")
        self.expect("T_LPARENTHESIS")
        cond = self.parse_expr()
        self.expect("T_RPARENTHESIS")
        body = self.parse_statement()
        return While(cond, body)

    def parse_do_while(self):
        self.expect("T_DO")
        body = self.parse_statement()
        self.expect("T_WHILE")
        self.expect("T_LPARENTHESIS")
        cond = self.parse_expr()
        self.expect("T_RPARENTHESIS")
        self.expect("T_SEMICOLON")
        return DoWhile(cond, body)

    def parse_for(self):
        self.expect("T_FOR")
        self.expect("T_LPARENTHESIS")

        init = None
        if not self.at("T_SEMICOLON"):
            if self.at("T_VAR") or self.at("T_CONST"):
                init = self.parse_var_decl(expect_semicolon=False)
            else:
                init = ExprStmt(self.parse_expr())
        self.expect("T_SEMICOLON")

        cond = None
        if not self.at("T_SEMICOLON"):
            cond = self.parse_expr()
        self.expect("T_SEMICOLON")

        step = None
        if not self.at("T_RPARENTHESIS"):
            step = self.parse_expr()
        self.expect("T_RPARENTHESIS")

        body = self.parse_statement()
        return For(init, cond, step, body)

    def parse_var_decl(self, expect_semicolon=True):
        kind = self.advance().kind  # T_VAR / T_CONST
        items = []
        while True:
            name_tok = self.peek()
            if name_tok.kind != "T_SYMBOL":
                self.error("变量声明需要标识符")
            self.advance()
            name = name_tok.value

            # Optional type annotation.
            if self.at("T_COLON"):
                self.advance()
                if self.peek().kind not in ("T_SYMBOL", "T_VOID", "T_INT",
                                            "T_REAL", "T_STRING", "T_OCTET"):
                    self.error("类型注解非法")
                self.advance()

            init = None
            if self.at("T_EQUAL"):
                self.advance()
                init = self.parse_expr_no_comma()
            items.append((name, init))

            if self.at("T_COMMA"):
                self.advance()
                continue
            break

        if expect_semicolon:
            self.expect("T_SEMICOLON")
        return VarDecl("var" if kind == "T_VAR" else "const", items)

    def parse_func_decl(self):
        self.expect("T_FUNCTION")
        name = self.expect("T_SYMBOL").value
        args, rest = self.parse_func_args()
        self.parse_optional_return_type()
        body = self.parse_block()
        return FuncDecl(name, args, rest, body)

    def parse_func_args(self):
        args = []
        rest = None
        if not self.at("T_LPARENTHESIS"):
            return args, rest

        self.advance()
        while not self.at("T_RPARENTHESIS") and not self.at("T_EOF"):
            if self.at("T_ASTERISK"):
                self.advance()
                rest = "*"
                break

            name_tok = self.expect("T_SYMBOL")
            if self.at("T_COLON"):
                self.advance()
                self.advance()

            if self.accept("T_ASTERISK"):
                rest = name_tok.value
                break

            default = None
            if self.at("T_EQUAL"):
                self.advance()
                default = self.parse_expr_no_comma()

            args.append((name_tok.value, default))

            if self.at("T_COMMA"):
                self.advance()
                continue
            break

        self.expect("T_RPARENTHESIS")
        return args, rest

    def parse_optional_return_type(self):
        if self.at("T_COLON"):
            self.advance()
            self.advance()

    def parse_class_decl(self):
        self.expect("T_CLASS")
        name = self.expect("T_SYMBOL").value

        bases = []
        if self.at("T_EXTENDS"):
            self.advance()
            bases.append(self.parse_expr_no_comma())
            while self.at("T_COMMA"):
                self.advance()
                if self.at("T_LBRACE"):
                    break
                bases.append(self.parse_expr_no_comma())

        body = self.parse_block()
        return ClassDecl(name, bases, body)

    def parse_property_decl(self):
        self.expect("T_PROPERTY")
        name = self.expect("T_SYMBOL").value
        self.expect("T_LBRACE")

        getter = None
        setter = None
        setter_param = "value"

        while not self.at("T_RBRACE") and not self.at("T_EOF"):
            if self.at("T_GETTER"):
                self.advance()
                if self.at("T_LPARENTHESIS"):
                    self.advance()
                    self.expect("T_RPARENTHESIS")
                self.parse_optional_return_type()
                getter = self.parse_block()
            elif self.at("T_SETTER"):
                self.advance()
                self.expect("T_LPARENTHESIS")
                if not self.at("T_RPARENTHESIS"):
                    setter_param = self.expect("T_SYMBOL").value
                    if self.at("T_COLON"):
                        self.advance()
                        self.advance()
                self.expect("T_RPARENTHESIS")
                setter = self.parse_block()
            else:
                break

        self.expect("T_RBRACE")
        return PropertyDecl(name, getter, setter, setter_param)

    def parse_switch(self):
        self.expect("T_SWITCH")
        self.expect("T_LPARENTHESIS")
        expr = self.parse_expr()
        self.expect("T_RPARENTHESIS")
        self.expect("T_LBRACE")

        cases = []
        while not self.at("T_RBRACE") and not self.at("T_EOF"):
            if self.at("T_CASE"):
                self.advance()
                value = self.parse_expr()
                self.expect("T_COLON")
                stmts = []
                while not self.at("T_CASE") and not self.at("T_DEFAULT") \
                        and not self.at("T_RBRACE") and not self.at("T_EOF"):
                    stmts.append(self.parse_statement())
                cases.append(Case(value, stmts))
            elif self.at("T_DEFAULT"):
                self.advance()
                self.expect("T_COLON")
                stmts = []
                while not self.at("T_CASE") and not self.at("T_DEFAULT") \
                        and not self.at("T_RBRACE") and not self.at("T_EOF"):
                    stmts.append(self.parse_statement())
                cases.append(Case(None, stmts))
            else:
                break

        self.expect("T_RBRACE")
        return Switch(expr, cases)

    def parse_case(self):
        self.expect("T_CASE")
        value = self.parse_expr()
        self.expect("T_COLON")
        return Case(value, [])

    def parse_with(self):
        self.expect("T_WITH")
        self.expect("T_LPARENTHESIS")
        expr = self.parse_expr()
        self.expect("T_RPARENTHESIS")
        body = self.parse_statement()
        return With(expr, body)

    def parse_try(self):
        self.expect("T_TRY")
        body = self.parse_statement()
        self.expect("T_CATCH")

        catch_name = None
        if self.at("T_LPARENTHESIS"):
            self.advance()
            if not self.at("T_RPARENTHESIS"):
                catch_name = self.expect("T_SYMBOL").value
            self.expect("T_RPARENTHESIS")

        catch_body = self.parse_statement()
        return Try(body, catch_name, catch_body)

    # Expression parsing.

    def parse_expr(self):
        expr = self.parse_comma_expr()
        # TJS permits postfix conditions in the form expr if condition.
        if self.at("T_IF"):
            self.advance()
            cond = self.parse_expr()
            return Cond(cond, expr, None)
        return expr

    def parse_expr_no_comma(self):
        return self.parse_assign()

    def parse_comma_expr(self):
        expr = self.parse_assign()
        while self.at("T_COMMA"):
            self.advance()
            right = self.parse_assign()
            expr = Comma(expr, right)
        return expr

    def parse_assign(self):
        left = self.parse_cond()
        if self.peek().kind in _ASSIGN_OPS:
            op = self.advance().kind
            right = self.parse_assign()
            return Assign(op, left, right)
        return left

    def parse_cond(self):
        cond = self.parse_binary(0)
        if self.at("T_QUESTION"):
            self.advance()
            then = self.parse_cond()
            self.expect("T_COLON")
            otherwise = self.parse_cond()
            return Cond(cond, then, otherwise)
        return cond

    def parse_binary(self, level):
        if level >= len(_BINARY_PRECEDENCE):
            return self.parse_unary()

        left = self.parse_binary(level + 1)
        ops = _BINARY_PRECEDENCE[level]
        while self.peek().kind in ops:
            if self.at("T_ASTERISK") and self.peek(1).kind in ("T_COMMA", "T_RPARENTHESIS"):
                break  # Postfix argument expansion, e.g. fn(array*).
            op = self.advance().kind
            right = self.parse_binary(level + 1)
            left = BinOp(op, left, right)
        return left

    def parse_unary(self):
        kind = self.peek().kind

        # Recognize casts such as (int), (real), and (string).
        if kind == "T_LPARENTHESIS" and self.peek(1).kind in _TYPE_CONV \
                and self.peek(2).kind == "T_RPARENTHESIS":
            self.advance()
            conv = self.advance().kind
            self.expect("T_RPARENTHESIS")
            operand = self.parse_unary()
            return UnOp(conv, operand)

        if kind in _TYPE_CONV:
            self.advance()
            return UnOp(kind, self.parse_unary())

        if kind == "T_NEW":
            token = self.advance()
            expr = self.parse_priority()
            if isinstance(expr, Call):
                node = New(expr.func, expr.args)
                node.line = expr.line
            else:
                node = New(expr, [])
                node.line = token.line
            return node

        if kind in _UNARY_OPS:
            self.advance()
            return UnOp(kind, self.parse_unary())

        # incontextof_expr [ "isvalid" ]  —— tjs.y:671
        left = self.parse_incontextof()
        if self.at("T_ISVALID"):
            self.advance()
            return UnOp("T_ISVALID", left)

        # incontextof_expr [ "instanceof" unary_expr ]  —— tjs.y:680
        if self.at("T_INSTANCEOF"):
            self.advance()
            right = self.parse_unary()
            return BinOp("T_INSTANCEOF", left, right)
        return left

    def parse_incontextof(self):
        left = self.parse_priority()
        if self.at("T_INCONTEXTOF"):
            self.advance()
            right = self.parse_incontextof()
            return BinOp("T_INCONTEXTOF", left, right)
        return left

    def parse_priority(self):
        token = self.peek()
        expr = self.parse_factor()
        if not hasattr(expr, "line"):
            expr.line = token.line

        while True:
            kind = self.peek().kind

            if kind == "T_LBRACKET":
                self.advance()
                index = self.parse_expr()
                self.expect("T_RBRACKET")
                expr = Index(expr, index)
                expr.line = self.tokens[self.pos - 1].line
                continue

            if kind == "T_DOT":
                self.advance()
                name = self.expect("T_SYMBOL")
                expr = Member(expr, name.value)
                expr.line = name.line
                continue

            if kind == "T_LPARENTHESIS":
                args = self.parse_call_args()
                expr = Call(expr, args)
                expr.line = self.tokens[self.pos - 1].line
                continue

            if kind == "T_INCREMENT":
                self.advance()
                expr = UnOp("T_POSTINCREMENT", expr)
                continue

            if kind == "T_DECREMENT":
                self.advance()
                expr = UnOp("T_POSTDECREMENT", expr)
                continue

            if kind == "T_EXCRAMATION":
                self.advance()
                expr = UnOp("T_EVAL", expr)
                continue

            break

        return expr

    def parse_factor(self):
        tok = self.peek()
        kind = tok.kind

        if kind == "T_CONSTVAL":
            self.advance()
            return Str(tok.value) if isinstance(tok.value, str) else Num(tok.value)

        if kind == "T_INTERPOLATION":
            self.advance()
            expression = Str("")
            for part in tok.value:
                if isinstance(part, str):
                    term = Str(part)
                else:
                    parser = Parser(part, self.filename)
                    term = UnOp("T_STRING", parser.parse_expr())
                    parser.expect("T_EOF")
                expression = BinOp("T_PLUS", expression, term)
            return expression

        if kind == "T_SYMBOL":
            self.advance()
            return Ident(tok.value)

        if kind == "T_THIS":
            self.advance()
            return This()

        if kind == "T_SUPER":
            self.advance()
            return Super()

        if kind == "T_GLOBAL":
            self.advance()
            return Global()

        if kind == "T_VOID":
            self.advance()
            return Void()

        if kind == "T_LPARENTHESIS":
            self.advance()
            if self.accept("T_CONST"):
                self.expect("T_RPARENTHESIS")
                if self.at("T_LBRACKET"):
                    return self.parse_array_literal()
                if self.at("T_PERCENT") and self.peek(1).kind == "T_LBRACKET":
                    return self.parse_dict_literal()
                self.error("Expected an Array or Dictionary after (const)")
            expr = self.parse_expr()
            self.expect("T_RPARENTHESIS")
            return expr

        if kind == "T_LBRACKET":
            return self.parse_array_literal()

        # Member lookup against the current with target.
        if kind == "T_DOT":
            self.advance()
            name = self.expect("T_SYMBOL").value
            return Member(UnOp("T_WITH_OBJECT", None), name)

        if kind == "T_PERCENT":
            if self.peek(1).kind == "T_LBRACKET":
                return self.parse_dict_literal()
            self.advance()
            return UnOp("T_PERCENT", self.parse_unary())

        if kind == "T_FUNCTION":
            return self.parse_func_expr()

        if kind == "T_REGEXP":
            self.advance()
            return Regex(tok.value[0], tok.value[1])

        if kind == "T_TRUE":
            self.advance()
            return Num(True)

        if kind == "T_FALSE":
            self.advance()
            return Num(False)

        if kind == "T_NULL":
            self.advance()
            return Null()

        if kind == "T_NAN":
            self.advance()
            return Num(float("nan"))

        if kind == "T_INFINITY":
            self.advance()
            return Num(float("inf"))

        self.error("意外的 token %s" % kind)

    def parse_array_literal(self):
        self.expect("T_LBRACKET")
        items = []
        while not self.at("T_RBRACKET") and not self.at("T_EOF"):
            if self.at("T_COMMA"):
                self.advance()
                items.append(None)
                continue
            items.append(self.parse_expr_no_comma())
            if self.at("T_COMMA"):
                self.advance()
                continue
            break
        self.expect("T_RBRACKET")
        return ArrayLit(items)

    def parse_dict_literal(self):
        self.expect("T_PERCENT")
        self.expect("T_LBRACKET")
        items = []
        while not self.at("T_RBRACKET") and not self.at("T_EOF"):
            if self.at("T_COMMA"):
                self.advance()
                continue

            # A dictionary key can be an expression or a symbol followed by a colon.
            if self.at("T_SYMBOL") and self.peek(1).kind == "T_COLON":
                key_tok = self.advance()
                self.advance()
                key = Str(key_tok.value)
            else:
                # The lexer maps => to a comma. Accept an explicit colon here and
                # let the pair parser handle the other form.
                key = self.parse_expr_no_comma()
                if self.at("T_COLON"):
                    self.advance()
                else:
                    self.expect("T_COMMA")

            value = self.parse_expr_no_comma()
            items.append((key, value))

            if self.at("T_COMMA"):
                self.advance()

        self.expect("T_RBRACKET")
        return DictLit(items)

    def parse_func_expr(self):
        self.expect("T_FUNCTION")
        name = None
        if self.at("T_SYMBOL"):
            name = self.advance().value
        args, rest = self.parse_func_args()
        self.parse_optional_return_type()
        body = self.parse_block()
        return FuncExpr(name, args, rest, body)

    def parse_call_args(self):
        self.expect("T_LPARENTHESIS")
        args = []

        if self.at("T_OMIT"):
            # The ... form forwards the current function's arguments.
            self.advance()
            self.expect("T_RPARENTHESIS")
            return None  # None represents ....

        while not self.at("T_RPARENTHESIS") and not self.at("T_EOF"):
            if self.at("T_COMMA"):
                self.advance()
                args.append(("normal", None))
                continue

            # Expand the value of *expr into arguments.
            if self.at("T_ASTERISK"):
                self.advance()
                if self.at("T_COMMA") or self.at("T_RPARENTHESIS"):
                    args.append(("expand", None))
                else:
                    args.append(("expand", self.parse_expr_no_comma()))
                if self.at("T_COMMA"):
                    self.advance()
                continue

            value = self.parse_expr_no_comma()
            args.append(("expand" if self.accept("T_ASTERISK") else "normal", value))
            if self.at("T_COMMA"):
                self.advance()
                if self.at("T_RPARENTHESIS"):
                    args.append(("normal", None))
            else:
                break

        self.expect("T_RPARENTHESIS")
        return args


# ============================================================================
# Public parsing entry points.
# ============================================================================


DEFAULT_PREPROCESSOR_SYMBOLS = {"kirikiriz": 1, "version": 0x0204001c}


def _directive_handler(symbols, filename):
    if symbols is None:
        symbols = DEFAULT_PREPROCESSOR_SYMBOLS.copy()

    def evaluate(source):
        from .interp import Interpreter, to_int

        interpreter = Interpreter()

        def int32(value):
            return ((to_int(value) & 0xffffffff) ^ 0x80000000) - 0x80000000

        def visit(expr):
            if isinstance(expr, Num) and isinstance(expr.value, int):
                return int32(expr.value)
            if isinstance(expr, Ident):
                return symbols.get(expr.name, 0)
            if isinstance(expr, Assign) and expr.op == "T_EQUAL" and isinstance(expr.target, Ident):
                result = visit(expr.value)
                symbols[expr.target.name] = result
                return result
            if isinstance(expr, Comma):
                visit(expr.left)
                return visit(expr.right)
            if isinstance(expr, UnOp) and expr.op in ("T_PLUS", "T_MINUS", "T_EXCRAMATION"):
                value = visit(expr.operand)
                return {"T_PLUS": value, "T_MINUS": int32(-value),
                        "T_EXCRAMATION": int(not value)}[expr.op]
            if isinstance(expr, BinOp):
                left, right = visit(expr.left), visit(expr.right)
                if expr.op in ("T_LOGICALAND", "T_LOGICALOR"):
                    return int(bool(left and right) if expr.op == "T_LOGICALAND" else bool(left or right))
                op = "T_BACKSLASH" if expr.op == "T_SLASH" else expr.op
                return int32(interpreter.binop(op, left, right))
            raise TjsParseError("Invalid preprocessor expression", filename=filename)

        parser = Parser(Lexer(source, filename).tokenize(), filename)
        expr = parser.parse_expr()
        parser.expect("T_EOF")
        return visit(expr)

    return evaluate


def parse(source, filename="<tjs>", *, line_offset=0, preprocessor=None):
    """Parse TJS2 source into a Program."""
    if source.startswith("#!"):
        source = "//" + source[2:]
    tokens = Lexer(source, filename, line_offset=line_offset,
                   directive=_directive_handler(preprocessor, filename)).tokenize()
    return Parser(tokens, filename).parse_program()


def parse_expression(source, filename="<tjs>", *, line_offset=0, preprocessor=None):
    """Parse a standalone expression for callers such as KAG eval tags."""
    tokens = Lexer(source, filename, line_offset=line_offset,
                   directive=_directive_handler(preprocessor, filename)).tokenize(stop=";")
    p = Parser(tokens, filename)
    expr = p.parse_expr()
    return expr


@lru_cache(maxsize=256)
def _parse_reusable_expression(source, filename, line_offset):
    return parse_expression(source, filename, line_offset=line_offset)


def _parse_runtime_expression(source, filename, line_offset, preprocessor):
    # Keep preprocessor directives and function bodies on the original path.
    # A directive can change symbols, and a function can carry its AST out of
    # this evaluation. Other cached nodes are read-only at run time.
    if (type(source) is str and len(source) <= 512 and "@" not in source and "function" not in source
            and type(filename) is str and len(filename) <= 512 and type(line_offset) is int):
        return _parse_reusable_expression(source, filename, line_offset)
    return parse_expression(source, filename, line_offset=line_offset, preprocessor=preprocessor)
