export async function initialize() {
    const response = await fetch(new URL("./rpkrkr-alphamovie.wasm", import.meta.url));
    if (!response.ok) throw new Error("Could not fetch the AlphaMovie decoder");
    const { instance } = await WebAssembly.instantiate(await response.arrayBuffer(), {
        wasi_snapshot_preview1: {
            proc_exit(code) { throw new Error("AlphaMovie decoder exited: " + code); },
        },
    });
    const wasm = instance.exports;
    wasm._initialize();
    const movies = new Map();
    const metadata = allocate(48);

    function bytes(pointer, size) {
        return new Uint8Array(wasm.memory.buffer, pointer, size);
    }

    function allocate(size) {
        const pointer = wasm.malloc(size || 1) >>> 0;
        if (!pointer) throw new Error("Decode error.");
        return pointer;
    }

    function errorText(code) {
        const pointer = wasm.rpkrkr_amv_error_text(code);
        const memory = new Uint8Array(wasm.memory.buffer);
        return new TextDecoder().decode(memory.subarray(pointer, memory.indexOf(0, pointer)));
    }

    function check(code) {
        if (code) throw new Error(errorText(code));
    }

    function read(fs, path, pointer, size) {
        const file = fs.open(path, "r");
        try {
            const buffer = bytes(pointer, size);
            for (let offset = 0; offset < size;) {
                const count = fs.read(file, buffer, offset, Math.min(size - offset, 256 * 1024));
                if (!count) throw new Error("File read error");
                offset += count;
            }
        } finally {
            fs.close(file);
        }
    }

    function write(fs, path, pointer, size) {
        const file = fs.open(path, "w");
        try {
            const buffer = bytes(pointer, size);
            for (let offset = 0; offset < size;) {
                const count = fs.write(file, buffer, offset, Math.min(size - offset, 256 * 1024));
                if (!count) throw new Error("Decode error.");
                offset += count;
            }
        } finally {
            fs.close(file);
        }
    }

    const operations = {
        open(fs, path) {
            const size = fs.stat(path).size;
            if (size < 40) return [0, 15]; // RPKRKR_AMV_FILE_READ_ERROR
            const data = allocate(size);
            let handle = 0;
            try {
                read(fs, path, data, size);
                handle = wasm.rpkrkr_amv_open(data, size, metadata) >>> 0;
                if (handle) movies.set(handle, { data, size });
                return [handle, new DataView(wasm.memory.buffer, metadata).getInt32(0, true)];
            } finally {
                if (!handle) wasm.free(data);
            }
        },
        close(_fs, handle) {
            const movie = movies.get(handle);
            if (movie) {
                wasm.rpkrkr_amv_close(handle);
                wasm.free(movie.data);
                movies.delete(handle);
            }
        },
        error(_fs, code) {
            return errorText(code);
        },
        info(_fs, handle) {
            check(wasm.rpkrkr_amv_get_info(handle, metadata));
            const view = new DataView(wasm.memory.buffer, metadata);
            return {
                frame_count: view.getUint32(0, true), fps_scale: view.getUint32(4, true),
                fps_rate: view.getUint32(8, true), width: view.getUint16(12, true),
                height: view.getUint16(14, true), alpha_encoding: view.getUint8(16),
                packet_count: view.getUint32(20, true),
            };
        },
        packet(_fs, handle, index) {
            check(wasm.rpkrkr_amv_get_packet(handle, index, metadata));
            const view = new DataView(wasm.memory.buffer, metadata);
            return {
                sequence: view.getUint32(0, true), left: view.getInt16(4, true),
                top: view.getInt16(6, true), width: view.getUint16(8, true),
                height: view.getUint16(10, true), alpha_offset: Number(view.getBigUint64(16, true)),
                alpha_size: Number(view.getBigUint64(24, true)),
            };
        },
        alpha(fs, handle, offset, size, path) {
            const movie = movies.get(handle);
            if (offset < 0 || size < 0 || offset + size > movie.size) throw new Error("Decode error.");
            write(fs, path, movie.data + offset, size);
        },
        decode(fs, handle, index, alphaSize, outputSize, path) {
            const output = allocate(outputSize);
            let alpha = 0;
            try {
                if (alphaSize) {
                    alpha = allocate(alphaSize);
                    read(fs, path, alpha, alphaSize);
                }
                check(wasm.rpkrkr_amv_decode_packet(handle, index, alpha, alphaSize, output, outputSize));
                write(fs, path, output, outputSize);
            } finally {
                wasm.free(alpha);
                wasm.free(output);
            }
        },
    };
    globalThis.rpkrkrAlphaMovie = (fs, operation, ...args) => {
        try {
            return JSON.stringify([true, operations[operation](fs, ...args) ?? null]);
        } catch (error) {
            return JSON.stringify([false, error.message]);
        }
    };
}
