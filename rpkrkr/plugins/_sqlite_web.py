"""Connect the TJS plugin to SQLite in the Ren'Py Web page."""

from base64 import b64decode, b64encode
import json


_OPERATIONS = frozenset((
    "close_v2", "sql", "step", "reset", "finalize", "column_count", "data_count",
    "column_type", "column_name", "errcode", "errmsg", "get_autocommit",
    "stmt_readonly", "interrupt",
))


def load():
    import emscripten

    if emscripten.run_script_int("typeof globalThis.rpkrkrSqlite === 'function' ? 1 : 0"):
        return _Library(emscripten)
    return None


class _Library:
    def __init__(self, emscripten):
        self.emscripten = emscripten
        self.file_bridge = self

    def _call(self, operation, *arguments):
        request = json.dumps((operation, arguments))
        response = self.emscripten.run_script_string(f"globalThis.rpkrkrSqlite(FS, ...{request})")
        result, error = json.loads(response)
        if error is not None:
            raise OSError(error)
        return result

    def __getattr__(self, name):
        if name in _OPERATIONS:
            return lambda *args: self._call(name, *args)
        raise AttributeError(name)

    def connect(self, path, readonly=False):
        return self._call("open", path, readonly)

    def prepare(self, handle, sql):
        return self._call("prepare", handle, sql)

    def bind_parameter_index(self, statement, name):
        return self._call("bind_parameter_index", statement, name.decode("utf-8"))

    def bind(self, statement, position, value):
        if isinstance(value, int):
            kind, value = 1, str(int(value))
        elif isinstance(value, float):
            kind, value = 2, str(value)
        elif isinstance(value, str):
            kind, value = 3, value
        elif isinstance(value, bytes):
            kind, value = 4, b64encode(value).decode("ascii")
        else:
            kind, value = 5, None
        return self._call("bind", statement, position, kind, value)

    def value(self, statement, index):
        kind, value = self._call("value", statement, index)
        if kind == 1:
            return int(value)
        if kind == 2:
            return float(value)
        if kind == 4:
            return b64decode(value)
        return value

    @staticmethod
    def text_value(value):
        return value or ""

    def add_contains_function(self, handle, name, translation=None):
        return self._call("contains", handle, name.decode("ascii"), translation or {})

    def limit_storage(self, handle):
        return self._call("authorize", handle)

    def stage(self, path):
        self._call("stage", path)

    def snapshot(self, handle, path):
        return self._call("snapshot", handle, path)

    def discard(self, directory):
        self._call("discard", directory)
