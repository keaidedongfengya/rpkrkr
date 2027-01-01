const MAX_VOCODER_BUFFER_BYTES = 32 * 1024 * 1024;
const MAX_MIDI_BANK_BYTES = 128 * 1024 * 1024;

function toBase64(bytes) {
    if (bytes.toBase64) return bytes.toBase64();
    const chunks = [];
    for (let offset = 0; offset < bytes.length; offset += 8192) {
        chunks.push(String.fromCharCode(...bytes.subarray(offset, offset + 8192)));
    }
    return btoa(chunks.join(""));
}

function fromBase64(data) {
    if (Uint8Array.fromBase64) return Uint8Array.fromBase64(data);
    const text = atob(data);
    const bytes = new Uint8Array(text.length);
    for (let i = 0; i < text.length; ++i) bytes[i] = text.charCodeAt(i);
    return bytes;
}

export async function initialize() {
    const files = new Map();
    const readers = new Map();
    const vocoders = new Map();
    let nextFile = 1;
    let wasm;
    const io = {
        read(id, pointer, count) {
            const { fs, file } = files.get(id);
            return fs.read(file, new Uint8Array(wasm.memory.buffer), pointer, count);
        },
        seek(id, offset, origin) {
            const { fs, file } = files.get(id);
            try {
                fs.llseek(file, Number(offset), origin);
                return 0;
            } catch {
                return -1;
            }
        },
        tell(id) {
            return BigInt(files.get(id).file.position);
        },
    };
    const response = await fetch(new URL("./rpkrkr-audio-pcm.wasm", import.meta.url));
    if (!response.ok) throw new Error("Could not fetch the PCM decoder");
    const { instance } = await WebAssembly.instantiate(await response.arrayBuffer(), {
        pcm_io: io,
        wasi_snapshot_preview1: { proc_exit(code) { throw new Error("PCM decoder exited: " + code); } },
    });
    wasm = instance.exports;
    wasm._initialize();

    function bytes(pointer, count) {
        return new Uint8Array(wasm.memory.buffer, pointer, count);
    }

    const operations = {
        open(fs, path, format) {
            const file = fs.open(path, "r");
            const id = nextFile++;
            files.set(id, { fs, file });
            let handle = 0;
            try {
                handle = wasm.rpkrkr_pcm_web_open(format, id);
                if (!handle) return null;
                readers.set(handle, id);
                return [handle, wasm.rpkrkr_pcm_rate(handle), wasm.rpkrkr_pcm_channels(handle)];
            } finally {
                if (!handle) {
                    files.delete(id);
                    fs.close(file);
                }
            }
        },
        frames(_fs, handle) {
            return Number(wasm.rpkrkr_pcm_frames(handle));
        },
        read(_fs, handle, first, count, channels) {
            const buffer = wasm.rpkrkr_pcm_web_buffer(count * channels * 2);
            if (!buffer) throw new Error("Could not allocate PCM sample buffer");
            try {
                const frames = wasm.rpkrkr_pcm_read(handle, BigInt(first), count, buffer);
                return toBase64(bytes(buffer, frames * channels * 2));
            } finally {
                wasm.rpkrkr_pcm_web_free(buffer);
            }
        },
        close(_fs, handle) {
            const id = readers.get(handle);
            const { fs, file } = files.get(id);
            try {
                wasm.rpkrkr_pcm_close(handle);
            } finally {
                readers.delete(handle);
                files.delete(id);
                fs.close(file);
            }
            return null;
        },
        midi_render(fs, bank, events, frames, output) {
            if (typeof wasm.rpkrkr_pcm_midi_render !== "function")
                throw new Error("The MIDI synthesizer is unavailable");
            const bankSize = fs.stat(bank).size;
            const eventSize = fs.stat(events).size;
            if (bankSize <= 0 || bankSize > MAX_MIDI_BANK_BYTES || eventSize % 8
                    || eventSize > (200000 + 16384) * 8
                    || !Number.isInteger(frames) || frames <= 0 || frames > 600 * 32000)
                throw new Error("Invalid MIDI synthesizer input");
            const outputSize = frames * 4;
            const pointer = wasm.rpkrkr_pcm_web_buffer(bankSize + eventSize + outputSize + 4);
            if (!pointer) throw new Error("Could not allocate MIDI synthesizer buffer");
            const packet = pointer + bankSize;
            const samples = packet + eventSize + (-(bankSize + eventSize) & 3);
            function readInput(path, address, size) {
                const file = fs.open(path, "r");
                try {
                    if (fs.read(file, bytes(address, size), 0, size) !== size)
                        throw new Error("Incomplete MIDI synthesizer input");
                } finally {
                    fs.close(file);
                }
            }
            try {
                readInput(bank, pointer, bankSize);
                if (eventSize) readInput(events, packet, eventSize);
                if (wasm.rpkrkr_pcm_midi_render(pointer, bankSize, packet, eventSize, frames, samples) !== frames)
                    throw new Error("Could not synthesize the MIDI track");
                fs.writeFile(output, bytes(samples, outputSize));
                return null;
            } finally {
                wasm.rpkrkr_pcm_web_free(pointer);
            }
        },
        vocoder_available() {
            return typeof wasm.rpkrkr_pcm_vocoder_forward === "function"
                && typeof wasm.rpkrkr_pcm_vocoder_overlap === "function"
                && typeof wasm.rpkrkr_pcm_vocoder_finish === "function";
        },
        vocoder_open(_fs, size, inputFrames, frames) {
            // Align every view to 8 bytes for the FFT's double pairs.
            const lengths = {
                input: (inputFrames + size * 1.5) * 2,
                window: size * 8,
                indices: size * 4,
                twiddles: (size - 1) * 16,
                scratch: size * 16,
                bins: (size / 2 + 1) * 16,
                output: (frames + size) * 4,
                weights: (frames + size) * 4,
                result: frames * 2,
            };
            const total = Object.values(lengths).reduce((sum, length) => sum + Math.ceil(length / 8) * 8, 0);
            // The Wasm heap retains any growth after the channel is freed.
            if (total > MAX_VOCODER_BUFFER_BYTES) return null;
            const pointer = wasm.rpkrkr_pcm_web_buffer(total);
            if (!pointer) return null;
            try {
                let next = pointer;
                const addresses = {};
                for (const [name, length] of Object.entries(lengths)) {
                    addresses[name] = next;
                    next += Math.ceil(length / 8) * 8;
                }
                for (const name of ["input", "output", "weights"]) bytes(addresses[name], lengths[name]).fill(0);
                vocoders.set(pointer, { size, frames, lengths, ...addresses });
                return pointer;
            } catch (error) {
                wasm.rpkrkr_pcm_web_free(pointer);
                throw error;
            }
        },
        vocoder_write(_fs, handle, name, offset, encoded) {
            const state = vocoders.get(handle);
            bytes(state[name], state.lengths[name]).set(fromBase64(encoded), offset);
            return null;
        },
        vocoder_forward(_fs, handle, offset) {
            const { size, input, window, indices, twiddles, scratch, bins, lengths } = vocoders.get(handle);
            wasm.rpkrkr_pcm_vocoder_forward(size, input + offset * 2, window, indices, twiddles, scratch, bins);
            return toBase64(bytes(bins, lengths.bins));
        },
        vocoder_overlap(_fs, handle, offset, encoded) {
            const { size, frames, window, indices, twiddles, scratch, bins, output, weights, lengths } = vocoders.get(handle);
            bytes(bins, lengths.bins).set(fromBase64(encoded));
            wasm.rpkrkr_pcm_vocoder_overlap(size, window, indices, twiddles, scratch, bins,
                output + offset * 4, weights + offset * 4, Math.min(size, frames + size - offset));
            return null;
        },
        vocoder_finish(_fs, handle) {
            const { size, frames, output, weights, result } = vocoders.get(handle);
            wasm.rpkrkr_pcm_vocoder_finish(output + size * 2, weights + size * 2, frames, result);
            return null;
        },
        vocoder_read(_fs, handle, first, count) {
            return toBase64(bytes(vocoders.get(handle).result + first * 2, count * 2));
        },
        vocoder_close(_fs, handle) {
            vocoders.delete(handle);
            wasm.rpkrkr_pcm_web_free(handle);
            return null;
        },
    };
    globalThis.rpkrkrAudioPCM = (fs, operation, ...args) => {
        try {
            return JSON.stringify([true, operations[operation](fs, ...args)]);
        } catch (error) {
            return JSON.stringify([false, String(error)]);
        }
    };
}
