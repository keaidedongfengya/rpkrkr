import initSQLite from "./rpkrkr-sqlite-runtime.mjs";

const CHUNK_SIZE = 1024 * 1024;
const TEXT_ENCODER = new TextEncoder();

function encodeBytes(bytes) {
    if (bytes.toBase64) return bytes.toBase64();
    const parts = [];
    for (let offset = 0; offset < bytes.length; offset += 16384) {
        parts.push(String.fromCharCode(...bytes.subarray(offset, offset + 16384)));
    }
    return btoa(parts.join(""));
}

export async function initialize() {
    const { capi, wasm, rpkrkrFilesystem: sqliteFS } = await initSQLite();
    if (!sqliteFS) throw new Error("SQLite Web filesystem is unavailable");
    const releaseFunction = wasm.installFunction(pointer => wasm.uninstallFunction(pointer), "v(p)");

    function withOutputPointer(call) {
        const scope = wasm.scopedAllocPush();
        try {
            const output = wasm.scopedAlloc(wasm.ptrSizeof);
            wasm.pokePtr(output, 0);
            return [call(output), wasm.peekPtr(output)];
        } finally {
            wasm.scopedAllocPop(scope);
        }
    }

    function bindBytes(bind, statement, index, bytes) {
        const scope = wasm.scopedAllocPush();
        try {
            const pointer = wasm.scopedAlloc(Math.max(1, bytes.length));
            wasm.heap8u().set(bytes, pointer);
            return bind(statement, index, pointer, bytes.length, capi.SQLITE_TRANSIENT);
        } finally {
            wasm.scopedAllocPop(scope);
        }
    }

    function stage(gameFS, path) {
        sqliteFS.mkdirTree(path.slice(0, path.lastIndexOf("/")));
        const input = gameFS.open(path, "r");
        try {
            const output = sqliteFS.open(path, "w");
            try {
                const buffer = new Uint8Array(CHUNK_SIZE);
                let count;
                while ((count = gameFS.read(input, buffer, 0, buffer.length))) {
                    sqliteFS.write(output, buffer, 0, count);
                }
            } finally {
                sqliteFS.close(output);
            }
        } finally {
            gameFS.close(input);
        }
    }

    function snapshot(gameFS, database, path) {
        const scope = wasm.scopedAllocPush();
        let pointer = 0;
        try {
            const size = wasm.scopedAlloc(8);
            wasm.poke(size, 0n, "i64");
            pointer = capi.sqlite3_serialize(database, "main", size, 0);
            const length = Number(wasm.peek(size, "i64"));
            if (!pointer && length) return capi.SQLITE_NOMEM;
            const stream = gameFS.open(path, "w");
            try {
                const heap = wasm.heap8u();
                for (let offset = 0; offset < length; offset += CHUNK_SIZE) {
                    gameFS.write(stream, heap, pointer + offset, Math.min(CHUNK_SIZE, length - offset));
                }
            } finally {
                gameFS.close(stream);
            }
            return capi.SQLITE_OK;
        } finally {
            if (pointer) capi.sqlite3_free(pointer);
            wasm.scopedAllocPop(scope);
        }
    }

    const operations = {
        open(_fs, path, readonly) {
            if (path.startsWith("/")) sqliteFS.mkdirTree(path.slice(0, path.lastIndexOf("/")));
            const flags = readonly ? capi.SQLITE_OPEN_READONLY : capi.SQLITE_OPEN_READWRITE | capi.SQLITE_OPEN_CREATE;
            return withOutputPointer(out => capi.sqlite3_open_v2(path, out, flags, 0));
        },
        prepare(_fs, database, sql) {
            return withOutputPointer(out => capi.sqlite3_prepare_v2(database, sql, -1, out, 0));
        },
        bind(_fs, statement, index, kind, value) {
            switch (kind) {
            case capi.SQLITE_INTEGER:
                return capi.sqlite3_bind_int64(statement, index, BigInt.asIntN(64, BigInt(value)));
            case capi.SQLITE_FLOAT:
                return capi.sqlite3_bind_double(statement, index, Number(value.replace("inf", "Infinity")));
            case capi.SQLITE_TEXT:
                return bindBytes(capi.sqlite3_bind_text, statement, index, TEXT_ENCODER.encode(value));
            case capi.SQLITE_BLOB:
                return bindBytes(capi.sqlite3_bind_blob, statement, index, Uint8Array.from(atob(value), c => c.charCodeAt(0)));
            default:
                return capi.sqlite3_bind_null(statement, index);
            }
        },
        value(_fs, statement, index) {
            const kind = capi.sqlite3_column_type(statement, index);
            switch (kind) {
            case capi.SQLITE_INTEGER:
                return [kind, String(capi.sqlite3_column_int64(statement, index))];
            case capi.SQLITE_FLOAT:
                return [kind, String(capi.sqlite3_column_double(statement, index))];
            case capi.SQLITE_TEXT:
                return [kind, capi.sqlite3_column_text(statement, index)];
            case capi.SQLITE_BLOB: {
                const pointer = capi.sqlite3_column_blob(statement, index);
                const length = capi.sqlite3_column_bytes(statement, index);
                return [kind, encodeBytes(wasm.heap8u().subarray(pointer, pointer + length))];
            }
            default:
                return [kind, null];
            }
        },
        contains(_fs, database, name, translation) {
            function normalize(text) {
                const chars = [];
                for (const char of text ?? "") {
                    const replacement = translation[char.codePointAt(0)];
                    if (replacement !== null) {
                        chars.push(typeof replacement === "number" ? String.fromCodePoint(replacement) : replacement ?? char);
                    }
                }
                return chars.join("");
            }
            const callback = wasm.installFunction((context, _argc, argv) => {
                try {
                    const a = capi.sqlite3_value_text(wasm.peekPtr(argv));
                    const b = capi.sqlite3_value_text(wasm.peekPtr(argv + wasm.ptrSizeof));
                    capi.sqlite3_result_int(context, Number(normalize(a).includes(normalize(b))));
                } catch (error) {
                    capi.sqlite3_result_error_js(context, error);
                }
            }, "v(pip)");
            // SQLite invokes xDestroy on close, replacement and registration failure.
            return capi.sqlite3_create_function_v2(database, name, 2, capi.SQLITE_UTF8, callback,
                callback, 0, 0, releaseFunction);
        },
        authorize(_fs, database) {
            return capi.sqlite3_set_authorizer(database, (_context, action, first, second) => {
                if (action === capi.SQLITE_ATTACH && first !== "" && first !== ":memory:") return capi.SQLITE_DENY;
                if (action === capi.SQLITE_PRAGMA && second !== 0 &&
                    ["temp_store_directory", "data_store_directory"].includes(String(first).toLowerCase())) {
                    return capi.SQLITE_DENY;
                }
                return capi.SQLITE_OK;
            }, 0);
        },
        stage,
        snapshot,
        discard(_fs, directory) {
            if (!sqliteFS.analyzePath(directory).exists) return;
            for (const name of sqliteFS.readdir(directory)) {
                if (name !== "." && name !== "..") sqliteFS.unlink(`${directory}/${name}`);
            }
            sqliteFS.rmdir(directory);
        },
    };

    const direct = new Set([
        "close_v2", "sql", "step", "reset", "finalize", "column_count", "data_count", "column_type",
        "column_name", "errcode", "errmsg", "get_autocommit", "stmt_readonly", "interrupt", "bind_parameter_index",
    ]);
    globalThis.rpkrkrSqlite = (gameFS, name, args) => {
        try {
            const result = direct.has(name) ? capi[`sqlite3_${name}`](...args) : operations[name](gameFS, ...args);
            return JSON.stringify([result ?? null, null]);
        } catch (error) {
            return JSON.stringify([null, String(error)]);
        }
    };
}
