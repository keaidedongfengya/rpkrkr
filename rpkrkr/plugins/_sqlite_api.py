"""The SQLite C API subset needed by the original TJS classes."""

import os
import sys
from ctypes import (
    CDLL, CFUNCTYPE, POINTER, byref, c_char_p, c_double, c_int, c_int64, c_void_p, string_at,
)
from functools import lru_cache
from pathlib import Path


_SIGNATURES = {
    "libversion": (c_char_p,),
    "compileoption_used": (c_int, c_char_p),
    "open_v2": (c_int, c_char_p, POINTER(c_void_p), c_int, c_char_p),
    "close_v2": (c_int, c_void_p),
    "prepare_v2": (c_int, c_void_p, c_char_p, c_int, POINTER(c_void_p), c_void_p),
    "sql": (c_char_p, c_void_p),
    "step": (c_int, c_void_p),
    "reset": (c_int, c_void_p),
    "finalize": (c_int, c_void_p),
    "bind_parameter_index": (c_int, c_void_p, c_char_p),
    "bind_null": (c_int, c_void_p, c_int),
    "bind_int64": (c_int, c_void_p, c_int, c_int64),
    "bind_double": (c_int, c_void_p, c_int, c_double),
    "bind_text": (c_int, c_void_p, c_int, c_char_p, c_int, c_void_p),
    "bind_blob": (c_int, c_void_p, c_int, c_char_p, c_int, c_void_p),
    "column_count": (c_int, c_void_p),
    "data_count": (c_int, c_void_p),
    "column_type": (c_int, c_void_p, c_int),
    "column_name": (c_char_p, c_void_p, c_int),
    "column_int64": (c_int64, c_void_p, c_int),
    "column_double": (c_double, c_void_p, c_int),
    "column_text": (c_char_p, c_void_p, c_int),
    "column_bytes": (c_int, c_void_p, c_int),
    "column_blob": (c_void_p, c_void_p, c_int),
    "errcode": (c_int, c_void_p),
    "errmsg": (c_char_p, c_void_p),
    "get_autocommit": (c_int, c_void_p),
    "stmt_readonly": (c_int, c_void_p),
    "interrupt": (None, c_void_p),
    "backup_init": (c_void_p, c_void_p, c_char_p, c_void_p, c_char_p),
    "backup_step": (c_int, c_void_p, c_int),
    "backup_finish": (c_int, c_void_p),
    "create_function_v2": (c_int, c_void_p, c_char_p, c_int, c_int, c_void_p,
                           c_void_p, c_void_p, c_void_p, c_void_p),
    "set_authorizer": (c_int, c_void_p, c_void_p, c_void_p),
    "value_text": (c_char_p, c_void_p),
    "result_int": (None, c_void_p, c_int),
}
_TRANSIENT = c_void_p(-1)
_SCALAR_FUNCTION = CFUNCTYPE(None, c_void_p, c_int, POINTER(c_void_p))
_AUTHORIZE = CFUNCTYPE(c_int, c_void_p, c_int, c_char_p, c_char_p, c_char_p, c_char_p)


@lru_cache(maxsize=1)
def load():
    if sys.platform == "ios" or os.environ.get("RENPY_PLATFORM", "").startswith("ios-"):
        try:
            return _Library(CDLL(None).rpkrkr_sqlite_symbol)
        except (OSError, AttributeError):
            return None
    if sys.platform == "win32":
        names = _desktop_paths("windows-x86_64", "rpkrkr_sqlite3.dll")
    elif sys.platform == "darwin":
        names = _desktop_paths("mac-universal", "librpkrkr_sqlite3.dylib")
    elif hasattr(sys, "getandroidapilevel"):
        names = ("librpkrkr_sqlite3.so", "libsqlite.so", None)
    elif sys.platform == "linux":
        bundled = os.path.join(os.path.dirname(sys.executable), "librpkrkr_sqlite3.so")
        names = (bundled, "libsqlite3.so.0", "libsqlite3.so", None)
    else:
        names = ("libsqlite3.so.0", "libsqlite3.so", None)
    for name in names:
        try:
            return _Library(name)
        except (OSError, AttributeError):
            continue
    return None


def _desktop_paths(platform, filename):
    runtime = "py{}-{}".format(sys.version_info.major, platform)
    if sys.executable and os.path.isabs(sys.executable):
        yield Path(sys.executable).resolve().parent / filename

    renpy = sys.modules.get("renpy")
    base = getattr(getattr(renpy, "config", None), "renpy_base", None)
    if base and os.path.isabs(base):
        yield Path(base) / "lib" / runtime / filename

    # Also support running the standalone compatibility suite from this checkout.
    yield Path(__file__).resolve().parents[2] / "sdk" / "lib" / runtime / filename


def connect(api, name, readonly=False):
    handle = c_void_p()
    # FULLMUTEX protects interrupt and SQLite calls made on the same connection.
    flags = (1 if readonly else 2 | 4) | 0x10000
    result = api.open_v2(os.fsencode(name) if os.name != "nt" else name.encode("utf-8"),
                         byref(handle), flags, None)
    return result, handle


def prepare(api, handle, sql):
    statement = c_void_p()
    result = api.prepare_v2(handle, sql.encode("utf-8"), -1, byref(statement), None)
    return result, statement


def bind(api, statement, position, value):
    if isinstance(value, int):
        return api.bind_int64(statement, position, value)
    if isinstance(value, float):
        return api.bind_double(statement, position, value)
    if isinstance(value, str):
        encoded = value.encode("utf-8")
        return api.bind_text(statement, position, encoded, len(encoded), _TRANSIENT)
    if isinstance(value, bytes):
        return api.bind_blob(statement, position, value, len(value), _TRANSIENT)
    return api.bind_null(statement, position)


def text_value(data):
    return (data or b"").decode("utf-8", errors="replace")


def value(api, statement, index):
    kind = api.column_type(statement, index)
    if kind == 1:
        return api.column_int64(statement, index)
    if kind == 2:
        return api.column_double(statement, index)
    if kind == 3:
        return text_value(api.column_text(statement, index))
    if kind == 4:
        pointer = api.column_blob(statement, index)
        return string_at(pointer, api.column_bytes(statement, index)) if pointer else b""
    return None


def add_contains_function(api, handle, name, translation=None):
    @_SCALAR_FUNCTION
    def contains(context, argc, values):
        a = text_value(api.value_text(values[0]))
        b = text_value(api.value_text(values[1]))
        if translation is not None:
            a, b = a.translate(translation), b.translate(translation)
        api.result_int(context, int(b in a))

    api.create_function_v2(handle, name, 2, 1, None, contains, None, None, None)
    return contains

def limit_storage(api, handle):
    @_AUTHORIZE
    def authorize(context, action, first, second, database, source):
        # SQLite sends a null filename when preparing a parameterized ATTACH.
        # Allow only the internal temporary attachment used by VACUUM.
        if action == 24:
            return 0 if first == b"" or first == b":memory:" else 1
        if action == 19 and second is not None and (first or b"").lower() in (
            b"temp_store_directory", b"data_store_directory",
        ):
            return 1
        return 0

    api.set_authorizer(handle, authorize, None)
    return authorize


class _Library:
    def __init__(self, source):
        resolve = source if callable(source) else None
        if resolve is None:
            self._library = CDLL(source)
        else:
            resolve.argtypes = (c_char_p,)
            resolve.restype = c_void_p
            self._library = resolve

        for name, (restype, *argtypes) in _SIGNATURES.items():
            symbol = "sqlite3_" + name
            if resolve is None:
                func = getattr(self._library, symbol)
                func.restype = restype
                func.argtypes = argtypes
            else:
                address = resolve(symbol.encode("ascii"))
                if not address:
                    raise AttributeError(symbol)
                func = CFUNCTYPE(restype, *argtypes)(address)
            setattr(self, name, func)

    connect = connect
    prepare = prepare
    bind = bind
    value = value
    add_contains_function = add_contains_function
    limit_storage = limit_storage
    text_value = staticmethod(text_value)
