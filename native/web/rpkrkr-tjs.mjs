const MAX_SOURCE_BYTES = 8 * 1024 * 1024;
const MAX_ACTIVE_BYTES = 16 * 1024 * 1024;
const MAX_ESCAPE_BYTES = 1024 * 1024;
const MAX_EVAL_PACKET_BYTES = 1024 * 1024;
const MAX_VM_PACKET_BYTES = 4 * 1024 * 1024;
const MAX_UINT32 = 0xffffffff;
const IDENT_BYTES = 256;
const OPERATOR_GROUPS = 128;
const CURSOR_BYTES = 12;
const SPAN_BYTES = 20;

export function createTjsSourceScanner(wasm) {
    if (wasm.rpkrkr_tjs_abi() !== 1 || typeof wasm.rpkrkr_tjs_scan_common !== "function") {
        throw new Error("Unsupported TJS scanner ABI");
    }
    const readers = new Map();
    let nextId = 1;
    let activeBytes = 0;

    function open(fs, path, length, width, stride, capacity, version = 1) {
        if (![length, width, stride, capacity].every(Number.isSafeInteger) || typeof path !== "string"
                || length < 1 || ![1, 4].includes(width) || length * width > MAX_SOURCE_BYTES
                || stride < 4 || stride > 128 || stride % 4 || capacity < 1 || capacity > 1024
                || (version !== 1 && version !== 2)) {
            return null;
        }
        const sourceBytes = length * width;
        const inputBytes = sourceBytes + IDENT_BYTES + OPERATOR_GROUPS * stride;
        const cursorOffset = (inputBytes + 3) & ~3;
        const bytes = cursorOffset + CURSOR_BYTES + SPAN_BYTES * capacity;
        if (activeBytes + bytes > MAX_ACTIVE_BYTES || !Number.isSafeInteger(nextId)) return null;
        const input = fs.readFile(path, { encoding: "binary" });
        if (!(input instanceof Uint8Array) || input.length !== inputBytes) return null;
        const pointer = wasm.malloc(bytes) >>> 0;
        if (!pointer) return null;
        try {
            new Uint8Array(wasm.memory.buffer, pointer, inputBytes).set(input);
            const cursor = pointer + cursorOffset;
            const id = nextId++;
            const kernel = version === 2 && typeof wasm.rpkrkr_tjs_scan_literals_v2 === "function"
                ? wasm.rpkrkr_tjs_scan_literals_v2 : wasm.rpkrkr_tjs_scan_common;
            readers.set(id, { pointer, cursor, sourceBytes, length, width, stride, capacity, bytes, kernel });
            activeBytes += bytes;
            return id;
        } catch (error) {
            wasm.free(pointer);
            throw error;
        }
    }

    function read(id, pos, col) {
        const reader = readers.get(id);
        if (reader === undefined || !Number.isSafeInteger(pos) || !Number.isSafeInteger(col)
                || pos < 0 || pos > reader.length || col < 1 || col > MAX_UINT32) {
            return null;
        }
        const { pointer, cursor, sourceBytes, length, width, stride, capacity, kernel } = reader;
        const spans = cursor + CURSOR_BYTES;
        let view = new DataView(wasm.memory.buffer, cursor, CURSOR_BYTES);
        view.setUint32(0, pos, true);
        view.setUint32(4, 0, true);
        view.setUint32(8, col, true);
        const count = kernel(pointer, length, width, cursor, pointer + sourceBytes,
            pointer + sourceBytes + IDENT_BYTES, stride, spans, capacity);
        if (!(0 <= count && count <= capacity)) return null;
        // At most 20 KiB per reply, regardless of the input length.
        const rows = new Uint8Array(wasm.memory.buffer, spans, SPAN_BYTES * count);
        view = new DataView(wasm.memory.buffer, cursor, CURSOR_BYTES);
        return [view.getUint32(0, true), view.getUint32(4, true), view.getUint32(8, true), count,
            btoa(String.fromCharCode(...rows))];
    }

    function escape(fs, path, length) {
        if (typeof wasm.rpkrkr_tjs_escape_c !== "function" || typeof path !== "string"
                || !Number.isSafeInteger(length) || length < 1 || length > MAX_ESCAPE_BYTES
                || activeBytes + 5 * length > MAX_ACTIVE_BYTES) return null;
        const input = fs.readFile(path, { encoding: "binary" });
        if (!(input instanceof Uint8Array) || input.length !== length) return null;
        const pointer = wasm.malloc(length * 5) >>> 0;
        if (!pointer) return null;
        try {
            new Uint8Array(wasm.memory.buffer, pointer, length).set(input);
            const output = pointer + length;
            const written = wasm.rpkrkr_tjs_escape_c(pointer, length, output, length * 4) >>> 0;
            if (written > length * 4) return null;
            fs.writeFile(path, new Uint8Array(wasm.memory.buffer, output, written));
            return written;
        } finally {
            wasm.free(pointer);
        }
    }

    function executionPacket(fs, kernel, limit, path, length) {
        if (typeof kernel !== "function" || typeof path !== "string"
                || !Number.isSafeInteger(length) || length < 1 || length > limit
                || activeBytes + length > MAX_ACTIVE_BYTES) return null;
        const input = fs.readFile(path, { encoding: "binary" });
        if (!(input instanceof Uint8Array) || input.length !== length) return null;
        const pointer = wasm.malloc(length) >>> 0;
        if (!pointer) return null;
        try {
            new Uint8Array(wasm.memory.buffer, pointer, length).set(input);
            if (kernel(pointer, length) !== 1) return null;
            fs.writeFile(path, new Uint8Array(wasm.memory.buffer, pointer, length));
            return 1;
        } finally {
            wasm.free(pointer);
        }
    }

    function scan(fs, action, ...args) {
        try {
            if (action === "open") return JSON.stringify(open(fs, ...args));
            if (action === "read") return JSON.stringify(read(...args));
            if (action === "escape") return JSON.stringify(escape(fs, ...args));
            if (action === "eval") return JSON.stringify(
                executionPacket(fs, wasm.rpkrkr_tjs_eval_run, MAX_EVAL_PACKET_BYTES, ...args));
            if (action === "vm") return JSON.stringify(
                executionPacket(fs, wasm.rpkrkr_tjs_vm_packet, MAX_VM_PACKET_BYTES, ...args));
            if (action === "close") {
                const [id] = args;
                const reader = readers.get(id);
                if (reader === undefined) return "null";
                readers.delete(id);
                activeBytes -= reader.bytes;
                wasm.free(reader.pointer);
                return "true";
            }
        } catch (_error) {
            return "null";
        }
        return "null";
    }
    scan.canEscape = typeof wasm.rpkrkr_tjs_escape_c === "function";
    scan.canEval = typeof wasm.rpkrkr_tjs_eval_run === "function";
    scan.canVM = typeof wasm.rpkrkr_tjs_vm_packet === "function";
    return scan;
}

export async function initialize() {
    const response = await fetch(new URL("./rpkrkr-tjs.wasm", import.meta.url));
    if (!response.ok) throw new Error("Could not fetch the TJS scanner");
    const { instance } = await WebAssembly.instantiate(await response.arrayBuffer());
    instance.exports._initialize();
    globalThis.rpkrkrTjsSourceScanner = createTjsSourceScanner(instance.exports);
}
