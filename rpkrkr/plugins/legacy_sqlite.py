"""TJS wrappers for the KiriKiri 2 SQLite plugin."""

import os
import sys
from contextlib import suppress
from queue import Empty, SimpleQueue
from shutil import copyfileobj
from tempfile import TemporaryDirectory
from threading import Event, RLock
from weakref import WeakKeyDictionary, WeakSet, WeakValueDictionary

from . import PythonPlugin
from .legacy_parsers import require
from .tjs import NULL, NativeClass, NativeFunction, TjsArray, TjsObject, TjsRuntimeError, to_bool, to_int, to_str


_SQLITE_CODES = {
    "SQLITE_OK": 0, "SQLITE_ERROR": 1, "SQLITE_INTERNAL": 2, "SQLITE_PERM": 3,
    "SQLITE_ABORT": 4, "SQLITE_BUSY": 5, "SQLITE_LOCKED": 6, "SQLITE_NOMEM": 7,
    "SQLITE_READONLY": 8, "SQLITE_INTERRUPT": 9, "SQLITE_IOERR": 10,
    "SQLITE_CORRUPT": 11, "SQLITE_NOTFOUND": 12, "SQLITE_FULL": 13,
    "SQLITE_CANTOPEN": 14, "SQLITE_PROTOCOL": 15, "SQLITE_EMPTY": 16,
    "SQLITE_SCHEMA": 17, "SQLITE_TOOBIG": 18, "SQLITE_CONSTRAINT": 19,
    "SQLITE_MISMATCH": 20, "SQLITE_MISUSE": 21, "SQLITE_NOLFS": 22,
    "SQLITE_AUTH": 23, "SQLITE_FORMAT": 24, "SQLITE_RANGE": 25,
    "SQLITE_NOTADB": 26, "SQLITE_ROW": 100, "SQLITE_DONE": 101,
}
_SQLITE_TYPES = {"SQLITE_INTEGER": 1, "SQLITE_FLOAT": 2, "SQLITE_TEXT": 3, "SQLITE_BLOB": 4, "SQLITE_NULL": 5}
_THREAD_STATES = {"INIT": 0, "WORKING": 1, "DONE": 2}


# Translation table used by the original ncnt SQL function.
_NORMALIZE = str.maketrans(
    (
        'ABCDEFGHIJKLMNOPQRSTUVWXYZＡＢＣＤＥＦＧＨＩＪＫＬＭＮＯＰＱＲＳＴＵＶＷＸＹＺａｂｃｄ'
        'ｅｆｇｈｉｊｋｌｍｎｏｐｑｒｓｔｕｖｗｘｙｚ１２３４５６７８９０あいうえおかきくけこさしすせそたちつてとなにぬね'
        'のはひふへほまみむめもやゆよらりるれろわゐゑをんぁぃぅぇぉっゃゅょがぎぐげござじずぜぞだぢづでどばびぶべぼぱぴぷ'
        'ぺぽアイウエオカキクケコサシスセソタチツテトナニヌネノハヒフヘホマミムメモヤユヨラリルレロワヰヱヲンァィゥェォッ'
        'ャュョガギグゲゴザジズゼゾダヂヅデドバビブベボパピプペポｧｨｩｪｫｯｬｭｮー・、。ｰ[]{}，．：；？！´｀＾￣'
        '＿〇ー―‐／＼～｜‘’“”（）〔〕［］｛｝〈〉《》「」『』【】＋－×＝＜＞￥＄％＃＆＊＠★●◎◆■▲▼※'
    ),
    (
        'abcdefghijklmnopqrstuvwxyzabcdefghijklmnopqrstuvwxyzabcd'
        'efghijklmnopqrstuvwxyz1234567890ｱｲｳｴｵｶｷｸｹｺｻｼｽｾｿﾀﾁﾂﾃﾄﾅﾆﾇﾈ'
        'ﾉﾊﾋﾌﾍﾎﾏﾐﾑﾒﾓﾔﾕﾖﾗﾘﾙﾚﾛﾜｲｴｦﾝｱｲｳｴｵﾂﾔﾕﾖｶｷｸｹｺｻｼｽｾｿﾀﾁﾂﾃﾄﾊﾋﾌﾍﾎﾊﾋﾌ'
        'ﾍﾎｱｲｳｴｵｶｷｸｹｺｻｼｽｾｿﾀﾁﾂﾃﾄﾅﾆﾇﾈﾉﾊﾋﾌﾍﾎﾏﾐﾑﾒﾓﾔﾕﾖﾗﾘﾙﾚﾛﾜｲｴｦﾝｱｲｳｴｵﾂ'
        "ﾔﾕﾖｶｷｸｹｺｻｼｽｾｿﾀﾁﾂﾃﾄﾊﾋﾌﾍﾎﾊﾋﾌﾍﾎｱｲｳｴｵﾂﾔﾕﾖ-･,.-()(),.:;?!'`^~"
        '_◯---/＼-|`\'""()()()()()()｢｣｢｣()+-x=<>\\$%#&*@☆○○◇□△▽*'
    ),
    (
        'ﾞ゛゜'
    ),
)


def _property(name, getter, setter=None):
    return NativeFunction(name, getter), NativeFunction(name, setter) if setter else None


def _key(storage, name):
    relative_name = getattr(storage, "relative_name", None)
    relative = relative_name(name) if relative_name else None
    if relative is not None:
        relative = relative.removeprefix("@savedir/")
    return os.path.normcase(relative if relative is not None else name.replace(chr(92), "/"))


class _StoredDatabase:
    def __init__(self, storage, name, readonly, api):
        self.storage = storage
        self.file_bridge = getattr(api, "file_bridge", None)
        self.directory = TemporaryDirectory(dir=os.environ.get("ANDROID_PRIVATE"),
                                            prefix="rpkrkr-sqlite-", ignore_cleanup_errors=True)
        self.path = os.path.join(self.directory.name, "database")
        self.name = name
        try:
            with storage.storage_open(name) as source:
                with open(self.path, "wb") as destination:
                    copyfileobj(source, destination, 1024 * 1024)
        except (FileNotFoundError, KeyError) as error:
            if readonly:
                self.directory.cleanup()
                raise FileNotFoundError(name) from error
            self.create = True
        except BaseException:
            self.directory.cleanup()
            raise
        else:
            self.create = False
            if self.file_bridge is not None:
                self.file_bridge.stage(self.path)

    def __del__(self):
        self.cleanup()

    def cleanup(self):
        directory = getattr(self, "directory", None)
        if directory is not None:
            self.directory = None
            if self.file_bridge is not None:
                with suppress(OSError):
                    self.file_bridge.discard(directory.name)
            directory.cleanup()

    def save(self, api, handle):
        path = os.path.join(self.directory.name, "backup")
        try:
            result = (self.file_bridge.snapshot(handle, path) if self.file_bridge is not None
                      else self._backup(api, handle, path))
            if result:
                return result
            with open(path, "rb") as source:
                with self.storage.storage_output(self.name) as target:
                    copyfileobj(source, target, 1024 * 1024)
            return 0
        finally:
            with suppress(FileNotFoundError):
                os.unlink(path)

    def _backup(self, api, handle, path):
        # A backup includes committed WAL pages and leaves the source connection open.
        result, destination = api.connect(path)
        try:
            if result:
                return result
            backup = api.backup_init(destination, b"main", handle, b"main")
            if not backup:
                return api.errcode(destination)
            result = api.backup_step(backup, -1)
            finish = api.backup_finish(backup)
            if result != 101 or finish:
                return finish or result
        finally:
            if destination:
                api.close_v2(destination)
        return 0


class _Database:
    def __init__(self, api, stored, name, readonly):
        self.api = api
        self.stored = stored
        self.readonly = readonly
        self.handle = None
        self.error = None
        self.dirty = False
        self.lock = RLock()
        self.callbacks = ()
        if api is None:
            return
        path = stored.path if stored else name
        result, self.handle = api.connect(path, readonly)
        if result:
            return
        self.callbacks = (api.limit_storage(self.handle),)
        if not readonly:
            _sql_command(self, "PRAGMA encoding='UTF-16le'")
            self.dirty = False
            self.callbacks += (
                api.add_contains_function(self.handle, b"cnt"),
                api.add_contains_function(self.handle, b"ncnt", _NORMALIZE),
            )

    def persist(self):
        if not self.handle or self.stored is None or not self.dirty or not self.api.get_autocommit(self.handle):
            return 0
        try:
            result = self.stored.save(self.api, self.handle)
        except OSError as error:
            self.error = (10, str(error))
            return 10
        if result:
            self.error = (result, "could not save SQLite database")
        else:
            self.dirty = False
        return result

    def close(self):
        with self.lock:
            if self.handle:
                self.persist()
                self.api.close_v2(self.handle)
                self.handle = None
                self.callbacks = ()
                self.stored = None

    def __del__(self):
        with suppress(Exception):
            self.close()


class _Statement:
    def __init__(self, database):
        self.database = database
        self.api = database.api
        self.pointer = None
        self.position = 1

    def open(self, sql):
        self.close()
        if not self.database.handle:
            return 14
        self.database.error = None
        result, self.pointer = self.api.prepare(self.database.handle, sql)
        self.position = 1
        return result

    def close(self):
        if self.pointer:
            self.api.finalize(self.pointer)
            self.pointer = None

    def __del__(self):
        with suppress(Exception):
            self.close()

    def reset(self):
        self.position = 1
        return self.api.reset(self.pointer) if self.pointer else 0

    def parameter_index(self, key):
        if isinstance(key, (int, float)):
            return to_int(key) + 1
        return self.api.bind_parameter_index(self.pointer, to_str(key).encode("utf-8"))

    def bind_at(self, value, position=None):
        if not self.pointer:
            return 21
        if position is not None and position is not NULL:
            self.position = self.parameter_index(position)
        code = self.api.bind(self.pointer, self.position, value)
        self.position += 1
        return code

    def bind_all(self, pairs):
        for key, value in pairs:
            code = self.api.bind(self.pointer, self.parameter_index(key), value)
            if code:
                return code
        return 0

    def step(self):
        if not self.pointer:
            return 21
        self.database.error = None
        code = self.api.step(self.pointer)
        if code in (100, 101) and not self.database.readonly and not self.api.stmt_readonly(self.pointer):
            self.database.dirty = True
        return code

    def count(self):
        return self.api.column_count(self.pointer) if self.pointer else 0

    def name(self, index):
        return self.api.text_value(self.api.column_name(self.pointer, index)) if 0 <= index < self.count() else ""

    def column(self, key):
        if isinstance(key, (int, float)):
            return to_int(key)
        if not isinstance(key, str):
            return -1
        name = key.casefold()
        return next((index for index in range(self.count()) if self.name(index).casefold() == name), -1)

    def kind(self, index):
        if self.pointer and 0 <= index < self.api.data_count(self.pointer):
            return self.api.column_type(self.pointer, index)
        return 5

    def value(self, index):
        return self.api.value(self.pointer, index) if self.kind(index) != 5 else None

    def row(self):
        return tuple(self.value(index) for index in range(self.count()))


def _bindings(value):
    if isinstance(value, TjsArray):
        return tuple(enumerate(value.items))
    if isinstance(value, TjsObject):
        return tuple(value.props.items())
    return ()


def _sql_command(database, sql):
    statement = _Statement(database)
    result = statement.open(sql)
    try:
        return result or statement.step()
    finally:
        statement.close()


class _Job:
    def __init__(self, statement, update_rows, progress):
        self.statement = statement
        self.update_rows = update_rows
        self.progress = progress
        self.cancelled = Event()
        self.executing = Event()
        self.finished = Event()
        self.events = SimpleQueue()
        self.background = False
        self.steps = self.run()

    def run(self):
        database = self.statement.database
        with database.lock:
            self.executing.set()
            try:
                return (yield from self.execute())
            finally:
                self.executing.clear()
                self.statement.close()

    def execute(self):
        statement = self.statement
        database = statement.database
        rows = self.update_rows
        updating = rows is not None
        yield ("working", None)
        if updating:
            code = _sql_command(database, "BEGIN TRANSACTION")
            if code != 101:
                return code
        transaction = updating
        count = 0
        code = 0
        try:
            changes = iter(rows) if updating else None
            while not self.cancelled.is_set():
                if updating:
                    params = next(changes, None)
                    if params is None:
                        break
                    code = statement.bind_all(params)
                    if not code:
                        code = statement.step()
                        while code == 100 and not self.cancelled.is_set():
                            code = statement.step()
                    statement.reset()
                    count += 1
                    if code != 101:
                        if self.progress > 0 and count % self.progress == 0:
                            yield ("progress", count)
                        break
                else:
                    code = statement.step()
                    if code != 100:
                        break
                    count += 1
                    yield ("row", statement.row())
                if self.progress > 0 and count % self.progress == 0:
                    yield ("progress", count)
            if self.cancelled.is_set():
                return 4
            if code not in (0, 101):
                return code
            if updating:
                result = _sql_command(database, "COMMIT")
                if result != 101:
                    return result
                transaction = False
            yield ("progress", count)
            return code
        finally:
            if transaction:
                _sql_command(database, "ROLLBACK")

    def worker(self):
        try:
            while True:
                self.events.put(next(self.steps))
        except StopIteration as done:
            self.events.put(("done", done.value))
        except Exception as error:
            self.events.put(("error", error))
        finally:
            self.finished.set()

    def stop(self):
        self.cancelled.set()
        if self.background:
            if self.executing.is_set():
                self.statement.api.interrupt(self.statement.database.handle)
            self.finished.wait()
        else:
            self.steps.close()
            self.statement.close()


class _Thread:
    def __init__(self, window, database, owner):
        self.window = window
        self.database = database
        self.owner = owner
        self.state = 0
        self.error_code = 0
        self.progress_count = 100
        self.select_result = None
        self.job = None


def install(context):
    try:
        if sys.platform == "emscripten":
            from . import _sqlite_web as sqlite_backend
        else:
            from . import _sqlite_api as sqlite_backend
    except (ImportError, OSError):
        api = None
    else:
        api = sqlite_backend.load()

    tjs = context.tjs
    storage = context.storage
    databases = WeakKeyDictionary()
    statements = WeakKeyDictionary()
    threads = WeakKeyDictionary()
    jobs = WeakSet()
    stored_databases = WeakValueDictionary()
    sqlite_class = NativeClass("Sqlite")
    statement_class = NativeClass("SqliteStatement")
    thread_class = NativeClass("SqliteThread")

    def close_database(instance):
        database = databases.get(instance)
        if database is None:
            return
        for owner, thread in tuple(threads.items()):
            if thread.database is database:
                abort(owner)
        for state in tuple(statements.values()):
            if state.database is database:
                state.close()
        database.close()

    def sqlite_ctor(this, args):
        require(args, 1, "Sqlite")
        name = to_str(args[0])
        readonly = to_bool(args[1]) if len(args) > 1 else False
        stored = database = None
        try:
            if api is not None and (name or readonly) and (name != ":memory:" or readonly):
                if storage.host_storage_unavailable(name) or not readonly and ">" in name:
                    raise FileNotFoundError(name)
                key = _key(storage, name)
                stored = stored_databases.get(key)
                if stored is None:
                    stored = stored_databases[key] = _StoredDatabase(storage, name, readonly, api)
            database = _Database(api, stored, name, readonly)
            if stored is not None and stored.create and database.handle and not api.errcode(database.handle):
                with storage.storage_output(name):
                    pass
                stored.create = False
        except OSError as error:
            if database is None:
                database = _Database(None, stored, "", readonly)
            database.error = (14, str(error))
            database.close()
        if api is None:
            database.error = (14, "SQLite support is unavailable in this Ren'Py build")
        databases[this] = database
        tjs.on_invalidate(this, close_database)

    def exec_sql(this, args, single=False):
        require(args, 1, "Sqlite.execValue" if single else "Sqlite.exec")
        database = databases[this]
        callback = args[2] if len(args) > 2 and hasattr(args[2], "call") else None
        statement = _Statement(database)
        with database.lock:
            result = statement.open(to_str(args[0]))
            row_value = None
            try:
                if not result and statement.pointer:
                    if len(args) > 1:
                        result = statement.bind_all(_bindings(args[1]))
                    if not result:
                        while (result := statement.step()) == 100:
                            if single:
                                row_value = statement.value(0)
                                break
                            if callback is not None:
                                tjs.call_function(callback, NULL, list(statement.row()), result_required=False)
            finally:
                statement.close()
                persist = database.persist()
        return row_value if single else bool(not persist and result in (0, 101))

    def transaction(this, sql):
        database = databases[this]
        with database.lock:
            return _sql_command(database, sql) == 101 and not database.persist()

    def error_code(database):
        if database.error is not None:
            return database.error[0]
        return database.api.errcode(database.handle) if database.handle else -1

    def error_message(database):
        if database.error is not None:
            return database.error[1]
        return database.api.text_value(database.api.errmsg(database.handle)) if database.handle else "database open failed"

    sqlite_class.methods.update({
        "Sqlite": NativeFunction("Sqlite", sqlite_ctor),
        "exec": NativeFunction("exec", exec_sql),
        "execValue": NativeFunction("execValue", lambda this, args: exec_sql(this, args, single=True)),
        "begin": NativeFunction("begin", lambda this, args: transaction(this, "BEGIN TRANSACTION")),
        "commit": NativeFunction("commit", lambda this, args: transaction(this, "COMMIT")),
        "rollback": NativeFunction("rollback", lambda this, args: transaction(this, "ROLLBACK")),
    })
    sqlite_class.properties["errorCode"] = _property("errorCode", lambda this, args: error_code(databases[this]))
    sqlite_class.properties["errorMessage"] = _property("errorMessage", lambda this, args: error_message(databases[this]))
    sqlite_class.members.update(_SQLITE_CODES)

    def open_statement(this, args):
        require(args, 1, "SqliteStatement.open")
        state = statements[this]
        with state.database.lock:
            code = state.open(to_str(args[0]))
            if not code and state.pointer and len(args) > 1:
                code = state.bind_all(_bindings(args[1]))
            return code

    def close_statement(this):
        state = statements[this]
        with state.database.lock:
            state.close()
            state.database.persist()

    def statement_ctor(this, args):
        require(args, 1, "SqliteStatement")
        if args[0] not in databases:
            raise TjsRuntimeError("use Sqlite class Object")
        state = _Statement(databases[args[0]])
        state.owner = args[0]
        statements[this] = state
        tjs.enable_missing_member_calls(this)
        tjs.on_invalidate(this, close_statement)
        if len(args) > 1 and open_statement(this, args[1:]):
            close_statement(this)
            raise TjsRuntimeError("failed to open state")

    def reset_statement(this, args):
        state = statements[this]
        with state.database.lock:
            return state.reset() or state.database.persist()

    def bind_statement(this, args):
        require(args, 1, "SqliteStatement.bind")
        state = statements[this]
        with state.database.lock:
            return state.bind_all(_bindings(args[0])) if state.pointer else 21

    def bind_at(this, args):
        require(args, 1, "SqliteStatement.bindAt")
        state = statements[this]
        with state.database.lock:
            return state.bind_at(args[0], args[1] if len(args) > 1 else None)

    def step_statement(this, args):
        state = statements[this]
        with state.database.lock:
            code = state.step()
            if code != 100:
                state.reset()
                persist = state.database.persist()
                if code == 101 and persist:
                    return persist
            return code

    def get_column(this, args, method, read):
        require(args, 1, "SqliteStatement." + method)
        state = statements[this]
        return read(state, state.column(args[0]))

    def get_statement(this, args):
        value = get_column(this, args, "get", _Statement.value)
        return args[1] if value is None and len(args) > 1 else value

    def missing_statement(this, args):
        require(args, 3, "SqliteStatement.missing")
        if to_int(args[0]):
            return False
        state = statements[this]
        index = state.column(args[1])
        setter = getattr(args[2], "setter", None)
        if index < 0 or setter is None:
            return False
        tjs.invoke(setter, this, [state.value(index)])
        return True

    statement_class.methods.update({
        "SqliteStatement": NativeFunction("SqliteStatement", statement_ctor),
        "open": NativeFunction("open", open_statement),
        "close": NativeFunction("close", lambda this, args: close_statement(this)),
        "reset": NativeFunction("reset", reset_statement),
        "bind": NativeFunction("bind", bind_statement),
        "bindAt": NativeFunction("bindAt", bind_at),
        "exec": NativeFunction("exec", step_statement),
        "step": NativeFunction("step", lambda this, args: step_statement(this, args) == 100),
        "isNull": NativeFunction("isNull", lambda this, args: get_column(this, args, "isNull", lambda st, i: st.kind(i) == 5)),
        "getType": NativeFunction("getType", lambda this, args: get_column(this, args, "getType", _Statement.kind)),
        "getName": NativeFunction("getName", lambda this, args: get_column(this, args, "getName", _Statement.name)),
        "get": NativeFunction("get", get_statement),
        "missing": NativeFunction("missing", missing_statement),
    })
    statement_class.properties["sql"] = _property("sql", lambda this, args: api.text_value(api.sql(statements[this].pointer)) if statements[this].pointer else "")
    statement_class.properties["count"] = _property("count", lambda this, args: api.data_count(statements[this].pointer) if statements[this].pointer else 0)
    statement_class.properties["columnCount"] = _property("columnCount", lambda this, args: statements[this].count())
    statement_class.members.update(_SQLITE_TYPES)

    def notify(instance, name, value):
        if instance.invalid:
            return
        callback = tjs.get_member(instance, name, ignore_property=True)
        if callback is not None:
            tjs.call_function(callback, instance, [value], result_required=False)

    def thread_ctor(this, args):
        require(args, 2, "SqliteThread")
        if not tjs.is_instance(args[0], "Window"):
            raise TjsRuntimeError("use Window class Object")
        if args[1] not in databases:
            raise TjsRuntimeError("use Sqlite class Object")
        threads[this] = _Thread(args[0], databases[args[1]], args[1])
        tjs.on_invalidate(this, abort)

    def abort(this):
        state = threads[this]
        job = state.job
        state.select_result = None
        if job is not None:
            job.stop()
            state.job = None
            with state.database.lock:
                state.database.persist()
            state.error_code = 4
            state.state = 2

            def notify_aborted():
                if state.job is None and state.state == 2:
                    notify(this, "onStateChange", 2)

            context.schedule(0, notify_aborted)

    def start_job(this, args, updating):
        require(args, 2 if updating else 1, "SqliteThread.update" if updating else "SqliteThread.select")
        state = threads[this]
        state.state = 0
        context.schedule(0, lambda: notify(this, "onStateChange", 0))
        if state.job is not None:
            raise TjsRuntimeError("already running")
        database = state.database
        statement = _Statement(database)
        with database.lock:
            result = statement.open(to_str(args[0]))
            state.error_code = result
            if result or not statement.pointer:
                statement.close()
                return False
            if not updating and len(args) > 1:
                state.error_code = statement.bind_all(_bindings(args[1]))
                if state.error_code:
                    statement.close()
                    return False
        rows = None
        if updating:
            array = args[1]
            if not isinstance(array, TjsArray):
                statement.close()
                raise TjsRuntimeError("SqliteThread.update requires an Array")
            rows = tuple(_bindings(row) for row in array.items)
        else:
            state.select_result = TjsArray()
        job = state.job = _Job(statement, rows, state.progress_count)
        jobs.add(job)
        try:
            job.background = context.run_in_background(job.worker)
        except RuntimeError:
            job.background = False

        def poll():
            try:
                if state.job is not job:
                    return
                if this.invalid or state.window.invalid:
                    abort(this)
                    return
                for _ in range(128):
                    if state.job is not job:
                        return
                    if job.background:
                        try:
                            kind, value = job.events.get_nowait()
                        except Empty:
                            return
                    else:
                        try:
                            kind, value = next(job.steps)
                        except StopIteration as done:
                            kind, value = "done", done.value
                    if kind == "row":
                        if state.select_result is not None:
                            state.select_result.items.append(TjsArray(value))
                    elif kind == "working":
                        state.state = 1
                        notify(this, "onStateChange", 1)
                    elif kind == "progress":
                        notify(this, "onProgress", value)
                    else:
                        state.job = None
                        if kind == "error":
                            storage.log("SqliteThread: " + str(value))
                            value = 1
                        with database.lock:
                            persist = database.persist()
                        state.error_code = (persist or value) if value in (0, 101) else value
                        state.state = 2
                        notify(this, "onStateChange", 2)
                        return
            finally:
                if state.job is job:
                    context.schedule(0, poll)

        context.schedule(0, poll)
        return True

    thread_class.methods.update({
        "SqliteThread": NativeFunction("SqliteThread", thread_ctor),
        "select": NativeFunction("select", lambda this, args: start_job(this, args, False)),
        "update": NativeFunction("update", lambda this, args: start_job(this, args, True)),
        "abort": NativeFunction("abort", lambda this, args: abort(this)),
    })
    thread_class.properties.update({
        "state": _property("state", lambda this, args: threads[this].state),
        "errorCode": _property("errorCode", lambda this, args: threads[this].error_code),
        "selectResult": _property("selectResult", lambda this, args: threads[this].select_result),
        "progressUpdateCount": _property("progressUpdateCount", lambda this, args: threads[this].progress_count,
                                         lambda this, args: setattr(threads[this], "progress_count", to_int(args[0]))),
    })
    thread_class.members.update(_THREAD_STATES)

    context.export("Sqlite", sqlite_class)
    context.export("SqliteStatement", statement_class)
    context.export("SqliteThread", thread_class)

    cleaned_up = False

    def cleanup():
        nonlocal cleaned_up
        if cleaned_up:
            return
        running = tuple(jobs)
        for state in tuple(threads.values()):
            state.job = None
        for job in running:
            job.stop()
        for state in tuple(statements.values()):
            state.close()
        # Closing connections can drop the last strong reference to a temporary database.
        stored_files = tuple(stored_databases.values())
        for database in tuple(databases.values()):
            database.close()
        for stored in stored_files:
            stored.cleanup()
        stored_databases.clear()
        cleaned_up = True

    def uninstall():
        if any(not owner.invalid for instances in (databases, statements, threads) for owner in instances):
            return False
        cleanup()
        return True

    context.defer(cleanup)
    return uninstall


PLUGINS = (PythonPlugin("sqlite3.dll", install),)
