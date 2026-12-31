"""Read initial window titles from static TJS startup statements."""

from collections import defaultdict
import posixpath

from .text import decode_text
from .xp3 import Xp3Error, normalize_archive_name
from .xp3_layout import STARTUP_SCRIPTS
from ..tjs import parser as tjs
from ..tjs.lexer import TjsLexError


def _member(expr, owner, name):
    return (isinstance(expr, tjs.Member) and expr.name == name
            and (isinstance(expr.obj, tjs.Ident) and expr.obj.name == owner
                 or isinstance(expr.obj, tjs.Member) and expr.obj.name == owner
                 and isinstance(expr.obj.obj, tjs.Global)))


def _binding(expr):
    if isinstance(expr, tjs.Ident):
        return expr.name
    if isinstance(expr, tjs.Member) and isinstance(expr.obj, tjs.Global):
        return expr.name
    return None


def _nodes(node):
    """Walk an immediate statement's syntax without entering deferred bodies."""
    if isinstance(node, tjs.Node) and not isinstance(
            node, (tjs.FuncDecl, tjs.FuncExpr, tjs.ClassDecl, tjs.PropertyDecl)):
        yield node
        for name in node.__slots__:
            yield from _nodes(getattr(node, name))
    elif isinstance(node, (list, tuple)):
        for child in node:
            yield from _nodes(child)


def find_script_title(scripts, *, encoding="auto"):
    """Follow literal startup includes and resolve simple title assignments.

    Input pairs are effective storage names and bytes (or zero-argument readers).
    The normal TJS preprocessor selects active branches. Runtime conditions,
    computed includes and calls are outside the supported subset.
    """
    files = {normalize_archive_name(path): raw for path, raw in scripts
             if path.lower().endswith(".tjs")}
    names = defaultdict(list)
    for path in files:
        names[posixpath.basename(path)].append(path)

    def locate(name, relative_to=""):
        name = normalize_archive_name(name)
        if name in files:
            return name
        relative = posixpath.normpath(posixpath.join(posixpath.dirname(relative_to), name))
        if relative in files:
            return relative
        matches = names.get(name, ())
        return matches[0] if len(matches) == 1 else None

    start = next((normalize_archive_name(path) for path in STARTUP_SCRIPTS
                  if normalize_archive_name(path) in files), None)
    if start is None:
        return None

    bindings = {}
    preprocessor = tjs.DEFAULT_PREPROCESSOR_SYMBOLS.copy()
    title = None
    remaining = 64

    def value(expr):
        if isinstance(expr, tjs.Str):
            return expr.value
        return bindings.get(_binding(expr))

    def invalidate(stmt):
        nonlocal title
        for node in _nodes(stmt):
            if isinstance(node, tjs.Assign):
                if _member(node.target, "System", "title"):
                    title = None
                bindings.pop(_binding(node.target), None)
            elif isinstance(node, tjs.VarDecl):
                for name, _ in node.items:
                    bindings.pop(name, None)
            elif isinstance(node, tjs.UnOp):
                if node.op in {"T_INCREMENT", "T_DECREMENT", "T_POSTINCREMENT", "T_POSTDECREMENT",
                               "T_DELETE", "T_INVALIDATE"}:
                    if _member(node.operand, "System", "title"):
                        title = None
                    bindings.pop(_binding(node.operand), None)
            elif isinstance(node, tjs.Call) and _member(node.func, "Scripts", "execStorage"):
                title = None
                bindings.clear()

    def visit(path, parents):
        nonlocal title, remaining
        if path in parents or len(parents) >= 16 or not remaining:
            return
        remaining -= 1
        raw = files[path]
        try:
            raw = raw() if callable(raw) else raw
            if raw is None or len(raw) > 1024 * 1024 or raw.startswith(b"\xfe\xfe"):
                return
            source = decode_text(raw, encoding).text
            if "\0" in source:
                return
            symbols = preprocessor.copy()
            program = tjs.parse(source, path, preprocessor=symbols)
        except (OSError, EOFError, Xp3Error, ValueError, TjsLexError, tjs.TjsParseError,
                ArithmeticError, RecursionError):
            return
        preprocessor.update(symbols)

        for stmt in program.stmts:
            if isinstance(stmt, tjs.VarDecl):
                for name, expr in stmt.items:
                    new_value = value(expr)
                    invalidate(expr)
                    bindings[name] = new_value
                continue
            if isinstance(stmt, tjs.ExprStmt):
                expr = stmt.expr
                if isinstance(expr, tjs.Assign):
                    new_value = value(expr.value) if expr.op == "T_EQUAL" else None
                    invalidate(expr.value)
                    if _member(expr.target, "System", "title"):
                        title = (new_value, path) if new_value else None
                        continue
                    name = _binding(expr.target)
                    if name is not None:
                        bindings[name] = new_value
                        continue
                elif (isinstance(expr, tjs.Call) and len(expr.args) == 1
                      and _member(expr.func, "Scripts", "execStorage")
                      and expr.args[0][0] == "normal" and isinstance(expr.args[0][1], tjs.Str)):
                    include = locate(expr.args[0][1].value, path)
                    if include is not None:
                        visit(include, (*parents, path))
                    continue
            invalidate(stmt)

    try:
        visit(start, ())
    except RecursionError:
        return None
    if title and title[0].strip() and "\0" not in title[0]:
        return title
    return None
