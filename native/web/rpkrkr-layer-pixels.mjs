const RECTANGLE_MODES = new Set(["rgb", "opaque_over", "alpha", "over", "additive", "layer_alpha_over_fixed", "photoshop"]);
const MAX_BYTES = 32 * 1024 * 1024;
const OPTIONAL_OPERATIONS = new Set(["layer_alpha_over_fixed", "mapped_lerp", "alpha_box_u8", "png_unfilter", "bmp_dither",
    "extrans_spans", "extrans_ripple", "color_key", "diff_rgba", "fast_shrink", "lightness_rgb", "stretch_copy_aa", "perspective_spans", "shrink_copy", "modulate_rgba", "btoa_rect", "ooze_color", "draw_bitmap_rgba", "weighted_resample"]);

function filterChain(wasm, target, source, targetSize, sourceSize, args, allocate) {
    const [width, height, steps] = args;
    const stride = width * 4;
    if (args.length !== 3 || !Number.isSafeInteger(width) || !Number.isSafeInteger(height)
            || width < 1 || height < 1 || stride * height !== targetSize
            || !Array.isArray(steps) || steps.length < 2 || steps.length > 256) return false;
    let needBlur = false;
    for (const step of steps) {
        if (!Array.isArray(step) || !step.slice(1).every(Number.isSafeInteger)) return false;
        const [name, left, top, right, bottom, a, b, c, d] = step;
        if (!(0 <= left && left < right && right <= width && 0 <= top && top < bottom && bottom <= height)) {
            return false;
        }
        if (name === "grayscale") {
            if (step.length !== 5 || typeof wasm.rpkrkr_pixels_grayscale !== "function") return false;
        } else if (name === "gamma") {
            if (step.length !== 7 || a < 0 || a + 768 > sourceSize || (b !== 0 && b !== 1)
                    || typeof wasm.rpkrkr_pixels_gamma !== "function") return false;
        } else if (name === "box_blur") {
            if (step.length !== 9 || a < 0 || a >= width || b < 0 || b >= height
                    || (c !== 0 && c !== 1) || (d !== 0 && d !== 1)
                    || typeof wasm.rpkrkr_pixels_box_blur !== "function") return false;
            needBlur = true;
        } else {
            return false;
        }
    }
    const columnsSize = width * 32;
    if (targetSize + sourceSize + (needBlur ? targetSize + columnsSize : 0) > MAX_BYTES) return false;
    const snapshot = needBlur ? allocate(targetSize) : 0;
    const scratch = needBlur && typeof wasm.rpkrkr_pixels_box_blur_workspace === "function"
        ? allocate(columnsSize) : 0;
    for (const [name, left, top, right, bottom, a, b, c, d] of steps) {
        const start = target + top * stride + left * 4;
        if (name === "grayscale") {
            wasm.rpkrkr_pixels_grayscale(start, stride, right - left, bottom - top);
        } else if (name === "gamma") {
            wasm.rpkrkr_pixels_gamma(start, stride, right - left, bottom - top, source + a, b);
        } else {
            new Uint8Array(wasm.memory.buffer).copyWithin(snapshot, target, target + targetSize);
            const options = [target, snapshot, width, height, left, top, right, bottom, a, b, c, d];
            const ok = scratch ? wasm.rpkrkr_pixels_box_blur_workspace(...options, scratch, width)
                : wasm.rpkrkr_pixels_box_blur(...options);
            if (!ok) return false;
        }
    }
    return true;
}

export function createPixelRunner(wasm) {
    if (wasm.rpkrkr_pixels_abi() !== 1) throw new Error("Unsupported layer pixel library ABI");
    const optionalOperations = new Set([...OPTIONAL_OPERATIONS]
        .filter(name => typeof wasm["rpkrkr_pixels_" + name] === "function"));
    function run(fs, name, root, sizes, args) {
        const allocated = [];
        const allocate = size => {
            if (!size) return 0;
            const pointer = wasm.malloc(size) >>> 0;
            if (!pointer) throw new Error("Layer pixel allocation failed");
            allocated.push(pointer);
            return pointer;
        };
        const transfer = (filename, pointer, size, writing = false) => {
            if (!size) return;
            const path = root + "/" + filename;
            const buffer = new Uint8Array(wasm.memory.buffer, pointer, size);
            const file = fs.open(path, writing ? "r+" : "r");
            try {
                const io = writing ? fs.write : fs.read;
                for (let offset = 0; offset < size;) {
                    const count = io.call(fs, file, buffer, offset, Math.min(size - offset, 256 * 1024));
                    if (count <= 0) throw new Error("Incomplete layer pixel buffer");
                    offset += count;
                }
            } finally {
                fs.close(file);
            }
        };
        const vector = (values, floating = false) => {
            const pointer = allocate(values.length * (floating ? 8 : 4));
            const view = new DataView(wasm.memory.buffer);
            values.forEach((value, index) => {
                if (floating) view.setFloat64(pointer + index * 8, value, true);
                else view.setUint32(pointer + index * 4, value, true);
            });
            return pointer;
        };

        try {
            const softLight = name === "photoshop_soft_light";
            const hasLookup = softLight || name === "extrans_ripple"
                || (name === "glyph_paint" && sizes.length === 5);
            if (sizes.length !== (hasLookup ? 5 : 4) || sizes.some(size => !Number.isSafeInteger(size) || size < 0)
                    || sizes.reduce((sum, size) => sum + size, 0) > MAX_BYTES) return "null";
            const [targetSize, sourceSize, columnSize, rowSize, lookupSize] = sizes;
            if (softLight && (lookupSize !== 65536 || !targetSize || !sourceSize
                    || typeof wasm.rpkrkr_pixels_photoshop_soft_light !== "function")) return "null";
            if (RECTANGLE_MODES.has(name) && typeof wasm["rpkrkr_pixels_" + name] !== "function") return "null";
            if (name === "layer_alpha_over" || (OPTIONAL_OPERATIONS.has(name)
                    && !optionalOperations.has(name))) return "null";
            if (name === "bilinear" && typeof wasm.rpkrkr_pixels_bilinear !== "function") return "null";
            if ((name === "convert_alpha" || name === "straight_alpha_for_blit" || name === "flip_horizontal")
                    && typeof wasm["rpkrkr_pixels_" + name] !== "function") return "null";
            if (name === "nine_patch" && typeof wasm.rpkrkr_pixels_nine_patch !== "function") return "null";
            if (name === "weighted" && typeof wasm.rpkrkr_pixels_weighted !== "function") return "null";
            if ((name === "glyph_paint" || name === "glyph_shadow")
                    && typeof wasm["rpkrkr_pixels_" + name] !== "function") return "null";
            const target = allocate(targetSize);
            const source = allocate(sourceSize);
            const columns = allocate(columnSize);
            const rows = allocate(rowSize);
            transfer("target", target, targetSize);
            transfer("source", source, sourceSize);
            transfer("columns", columns, columnSize);
            transfer("rows", rows, rowSize);
            let changed = null, writeBack = true;

            if (name === "alpha_box_u8" || name === "png_unfilter" || name === "bmp_dither") {
                const [width, height, a, b, c] = args;
                const pixels = width * height;
                if (args.some(value => !Number.isSafeInteger(value) || value < 1 || value > 16777216)
                        || !Number.isSafeInteger(pixels) || pixels > 16777216 || columnSize || rowSize) return "null";
                if (name === "alpha_box_u8") {
                    if (args.length !== 3 || width > 262144 || a >= Math.max(width, height)
                            || targetSize !== pixels || sourceSize !== pixels
                            || 2 * pixels + width * 4 > MAX_BYTES) return "null";
                } else if (name === "png_unfilter") {
                    const row = Math.ceil(width * a * b / 8);
                    if (args.length !== 5 || a > 4 || (b !== 8 && (a !== 1 || ![1, 2, 4].includes(b)))
                            || (c !== 1 && c !== 255 / ((1 << b) - 1))
                            || targetSize !== pixels * a || targetSize > 16777216 || sourceSize !== (row + 1) * height
                            || targetSize + sourceSize + (b === 8 ? 0 : 2 * row) > MAX_BYTES) return "null";
                } else if (args.length !== 3 || a !== Math.ceil(width / 4) * 4
                           || sourceSize !== pixels * 4 || targetSize !== a * height) return "null";
                if (!wasm["rpkrkr_pixels_" + name](target, source, ...args)) return "null";
            } else if (RECTANGLE_MODES.has(name)) {
                const [targetStride, sourceStride, ...options] = args;
                wasm["rpkrkr_pixels_" + name](target, targetStride, source, sourceStride, ...options);
            } else if (softLight) {
                const [targetStride, sourceStride, ...options] = args;
                const lookup = allocate(lookupSize);
                transfer("lookup", lookup, lookupSize);
                wasm.rpkrkr_pixels_photoshop_soft_light(target, targetStride, source, sourceStride,
                    ...options, lookup);
            } else if (name === "color_key") {
                const [count, key] = args;
                if (args.length !== 2 || !args.every(Number.isSafeInteger)
                        || count <= 0 || count * 4 !== targetSize || key < 0 || key > 0xffffff
                        || sourceSize || columnSize || rowSize) return "null";
                wasm.rpkrkr_pixels_color_key(target, count, key);
            } else if (name === "diff_rgba") {
                const [width, height, mode, same, color] = args;
                if (args.length !== 5 || !args.every(Number.isSafeInteger) || width <= 0 || height <= 0
                        || width * height * 4 !== targetSize || targetSize !== sourceSize
                        || ![0, 1, 6, 10, 14].includes(mode) || same < 0 || same > 0xffffffff
                        || color < 0 || color > 0xffffffff || columnSize || rowSize) return "null";
                const bounds = mode === 1 ? allocate(16) : 0;
                const count = wasm.rpkrkr_pixels_diff_rgba(target, source, ...args, bounds);
                if (bounds && count) {
                    const view = new DataView(wasm.memory.buffer);
                    changed = [0, 4, 8, 12].map(offset => view.getUint32(bounds + offset, true));
                } else if (!bounds) {
                    changed = [count, 0, 0, 0];
                }
                writeBack = mode > 1;
            } else if (name === "fast_shrink") {
                const [sw, sh, dw, dh, sx, sy] = args;
                if (args.length !== 6 || !args.every(size => Number.isSafeInteger(size) && size > 0)
                        || sw * sh * 4 !== sourceSize || dw * dh * 4 !== targetSize
                        || sx > sw || sy > sh || dw !== Math.ceil(sw / sx) || dh !== Math.ceil(sh / sy)
                        || columnSize || rowSize) return "null";
                wasm.rpkrkr_pixels_fast_shrink(target, source, ...args);
            } else if (name === "nearest") {
                const [pitch, ...options] = args;
                wasm.rpkrkr_pixels_nearest(target, pitch, source, columns, rows, ...options);
            } else if (name === "modulate_rgba") {
                const [count, hue, saturation, lightness] = args;
                if (args.length !== 4 || !Number.isSafeInteger(count) || count <= 0 || count * 4 !== targetSize
                        || !args.slice(1).every(Number.isFinite) || sourceSize || columnSize || rowSize
                        || !wasm.rpkrkr_pixels_modulate_rgba(target, ...args)) return "null";
            } else if (name === "perspective_spans") {
                const [width, height, sw, sh] = args;
                if (args.length !== 4 || !args.every(value => Number.isSafeInteger(value) && value > 0)
                        || width * height * 4 !== targetSize || sw * sh * 4 !== sourceSize
                        || !columnSize || columnSize % 40 || rowSize
                        || !wasm.rpkrkr_pixels_perspective_spans(target, source, ...args, columns, columnSize)) return "null";
            } else if (name === "stretch_copy_aa") {
                const [width, height, swidth, sheight, dx, dy, dw, dh, sx, sy, sw, sh] = args;
                if (args.length !== 12 || !args.every(value => Number.isInteger(value) && value >= 0 && value <= 0x7fffffff)
                        || Math.min(width, height, swidth, sheight, dw, dh, sw, sh) < 1
                        || dx + dw > width || dy + dh > height || sx + sw > swidth || sy + sh > sheight
                        || width * height * 4 !== targetSize || swidth * sheight * 4 !== sourceSize || columnSize || rowSize
                        || !wasm.rpkrkr_pixels_stretch_copy_aa(target, source, ...args)) return "null";
            } else if (name === "shrink_copy") {
                const [width, height, swidth, sheight, left, top, dw, dh] = args;
                if (args.length !== 8 || !args.every(value => Number.isInteger(value) && value >= 0 && value <= 0x7fffffff)
                        || Math.min(width, height, swidth, sheight, dw, dh) < 1 || left + dw > width || top + dh > height
                        || width * height * 4 !== targetSize || swidth * sheight * 4 !== sourceSize
                        || columnSize < (2 * dw + 1) * 4 || rowSize < (2 * dh + 1) * 4
                        || columnSize % 4 || rowSize % 4 || !wasm.rpkrkr_pixels_shrink_copy(
                            target, source, ...args, columns, columnSize / 4, rows, rowSize / 4)) return "null";
            } else if (name === "btoa_rect") {
                const [stride, sourceStride, width, height, mode, threshold] = args;
                if (args.length !== 6 || !args.every(Number.isSafeInteger) || width < 1 || height < 1
                        || ![0, 1, 2].includes(mode) || threshold < 0 || threshold > 255
                        || stride < width * 4 || sourceStride < width * 4 || columnSize || rowSize
                        || (height - 1) * stride + width * 4 !== targetSize
                        || (height - 1) * sourceStride + width * 4 !== sourceSize
                        || !wasm.rpkrkr_pixels_btoa_rect(target, stride, source, sourceStride, width, height,
                            mode, threshold)) return "null";
            } else if (name === "ooze_color") {
                const [width, height, levels] = args;
                const count = width * height;
                if (args.length !== 3 || !args.every(Number.isSafeInteger) || width < 1 || height < 1
                        || levels < 1 || levels > count || count * 4 !== targetSize || count * 9 > MAX_BYTES
                        || sourceSize || columnSize || rowSize
                        || !wasm.rpkrkr_pixels_ooze_color(target, width, height, levels)) return "null";
            } else if (name === "draw_bitmap_rgba") {
                const [width, height, sw, sh, left, top, right, bottom, options, mode] = args;
                const geometry = args.slice(0, 8);
                if (args.length !== 10 || !geometry.every(value => Number.isSafeInteger(value)
                        && value >= 0 && value < 0x80000000)
                        || Math.min(width, height, sw, sh) < 1 || left >= right || top >= bottom
                        || right > width || bottom > height || width * height * 4 !== targetSize
                        || sw * sh * 4 !== sourceSize || targetSize + sourceSize + 80 > MAX_BYTES
                        || columnSize || rowSize || mode !== 1 || !Array.isArray(options) || options.length !== 10
                        || options.some(value => !Number.isFinite(value) || Math.abs(value) > 2 ** 512)
                        || options[8] <= 0 || options[9] <= 0
                        || !wasm.rpkrkr_pixels_draw_bitmap_rgba(target, source, ...geometry, vector(options, true), mode))
                    return "null";
            } else if (name === "mapped_lerp") {
                const [width, height, left, top, right, bottom, ox, oy, effectWidth, background, ratio, coverage] = args;
                const plane = width * height * 4;
                const xBytes = (right - left) * 4;
                const maps = xBytes + (bottom - top) * 8;
                if (args.length !== 12 || !args.every(Number.isSafeInteger)
                        || args.slice(0, 9).some(value => value < -0x80000000 || value > 0x7fffffff)
                        || width < 1 || height < 1 || left < 0 || top < 0 || left >= right || top >= bottom
                        || right > effectWidth || left + ox < 0 || right + ox > width
                        || top + oy < 0 || bottom + oy > height
                        || plane !== targetSize || plane !== sourceSize || plane !== rowSize
                        || background < 0 || background > 0xffffffff || ratio < 0 || ratio > 255
                        || ![0, 1].includes(coverage) || maps + coverage * 65536 !== columnSize) return "null";
                if (!wasm.rpkrkr_pixels_mapped_lerp(target, source, rows, ...args.slice(0, 9), columns,
                    columns + xBytes, background, ratio, coverage ? columns + maps : 0)) return "null";
            } else if (name === "extrans_spans" || name === "extrans_ripple") {
                const ripple = name === "extrans_ripple";
                const [width, height, left, top, right, bottom, ox, oy, w, h] = args;
                const plane = width * height * 4;
                if (args.length !== (ripple ? 16 : 14) || !args.every(Number.isSafeInteger)
                        || args.slice(0, 10).some(value => value < -0x80000000 || value > 0x7fffffff)
                        || width < 1 || height < 1 || w < 1 || h < 1 || w * h > 16777216
                        || left < 0 || top < 0 || right <= left || bottom <= top || right > w || bottom > h
                        || left + ox < 0 || right + ox > width || top + oy < 0 || bottom + oy > height
                        || plane !== targetSize || plane !== sourceSize || plane !== rowSize) return "null";
                if (ripple) {
                    const [cx, cy, ratio, transparent, margin, mask] = args.slice(10);
                    if (cx < 0 || cy < 0 || cx >= w || cy >= h || ratio < 0 || ratio > 255
                            || ![0, 1].includes(transparent) || margin < 0 || margin > 0x7fffffff
                            || ![511, 1023, 2047, 4095].includes(mask)
                            || Math.max(cx, w - cx) * Math.max(cy, h - cy) * 4 !== columnSize
                            || (mask + 1) * 8 !== lookupSize) return "null";
                    const moves = allocate(lookupSize);
                    transfer("lookup", moves, lookupSize);
                    if (!wasm.rpkrkr_pixels_extrans_ripple(target, source, rows, ...args, columns, moves)) return "null";
                } else {
                    const [color, white, wrap, count] = args.slice(10);
                    if (color < 0 || color > 0xffffffff || white < 0 || white > 0xffffffff
                            || ![0, 1].includes(wrap) || count < 0 || count > 512 * 1024
                            || count * 36 !== columnSize) return "null";
                    if (!wasm.rpkrkr_pixels_extrans_spans(target, source, rows, ...args.slice(0, 13),
                        columns, count)) return "null";
                }
            } else if (name === "bilinear") {
                const [targetStride, sourceStride, width, height, sampleWidth, sampleHeight,
                    sx, sy, sw, sh, x, y, dw, dh, operation, opacity, compensated] = args;
                if (args.length !== 17 || args.some(value => !Number.isInteger(value)
                        || value < -0x80000000 || value > 0x7fffffff)
                        || width < 1 || height < 1 || sampleWidth < 1 || sampleHeight < 1
                        || Math.max(sx, 0) + sampleWidth > sx + sw || Math.max(sy, 0) + sampleHeight > sy + sh
                        || x < 0 || y < 0 || x + width > dw || y + height > dh
                        || (operation !== 0 && operation !== 2) || opacity < 0 || opacity > 255
                        || (compensated !== 0 && compensated !== 1)
                        || targetStride < width * 4 || sourceStride < sampleWidth * 4
                        || (height - 1) * targetStride + width * 4 > targetSize
                        || (sampleHeight - 1) * sourceStride + sampleWidth * 4 > sourceSize) return "null";
                wasm.rpkrkr_pixels_bilinear(target, targetStride, source, sourceStride, ...args.slice(2));
            } else if (name === "nine_patch") {
                const [targetStride, sourceStride, width, height, x, y, sourceWidth, sourceHeight,
                    center, compensated] = args;
                const sampleBytes = (sourceWidth + (center ? 0 : 1)) * 4;
                if (args.length !== 10 || args.some(value => !Number.isInteger(value)
                        || value < 0 || value > 0x7fffffff)
                        || Math.min(width, height, x, y, sourceWidth, sourceHeight) < 1
                        || x + sourceWidth > 0x7fffffff || y + sourceHeight > 0x7fffffff
                        || ![0, 1].includes(center) || ![0, 1].includes(compensated)
                        || (!center && (sourceWidth === 1 || (sourceHeight !== 1 && sourceHeight !== height)))
                        || targetStride < width * 4 || sourceStride < sampleBytes
                        || (height - 1) * targetStride + width * 4 > targetSize
                        || (sourceHeight - 1) * sourceStride + sampleBytes > sourceSize) return "null";
                wasm.rpkrkr_pixels_nine_patch(target, targetStride, source, sourceStride, ...args.slice(2));
            } else if (name === "weighted_resample") {
                const [targetStride, sourceStride, width, height, sx, sy, sw, sh, x, y, dw, dh,
                    sampling, compensated, operation, opacity, budget] = args;
                if (args.length !== 17 || args.some(value => !Number.isSafeInteger(value)
                        || value < 0 || value > 0x7fffffff)
                        || Math.min(width, height, sw, sh) < 1 || sx + sw > 0x7fffffff || sy + sh > 0x7fffffff
                        || x + width > dw || y + height > dh || ![2, 14].includes(sampling)
                        || (sampling === 14 && (dw > sw || dh > sh)) || ![0, 1].includes(compensated)
                        || ![0, 2].includes(operation) || opacity > 255 || columnSize || rowSize
                        || budget < 1 || targetSize + sourceSize + budget > MAX_BYTES
                        || targetStride < width * 4 || sourceStride < sw * 4
                        || (height - 1) * targetStride + width * 4 > targetSize
                        || (sh - 1) * sourceStride + sw * 4 > sourceSize) return "null";
                if (!wasm.rpkrkr_pixels_weighted_resample(target, targetStride, source, sourceStride,
                    ...args.slice(2))) return "null";
            } else if (name === "weighted") {
                const [targetStride, sourceStride, width, height, sampleWidth, sampleHeight,
                    xDivisor, yDivisor, operation, opacity] = args;
                const scratchSize = sampleWidth * 4;
                if (args.length !== 10 || args.some(value => !Number.isInteger(value)
                        || value < 0 || value > 0x7fffffff)
                        || width < 1 || height < 1 || sampleWidth < 1 || sampleHeight < 1
                        || xDivisor < 1 || yDivisor < 1 || (operation !== 0 && operation !== 2) || opacity > 255
                        || targetStride < width * 4 || sourceStride < scratchSize || !columns || !rows
                        || targetSize + sourceSize + columnSize + rowSize + scratchSize > MAX_BYTES
                        || (height - 1) * targetStride + width * 4 > targetSize
                        || (sampleHeight - 1) * sourceStride + scratchSize > sourceSize) return "null";
                if (!wasm.rpkrkr_pixels_weighted(target, targetStride, source, sourceStride,
                    width, height, sampleWidth, sampleHeight, columns, columnSize, rows, rowSize,
                    xDivisor, yDivisor, operation, opacity)) return "null";
            } else if (name === "box_blur") {
                if (!wasm.rpkrkr_pixels_box_blur(target, source, ...args)) return "null";
            } else if (name === "filter_chain") {
                if (!filterChain(wasm, target, source, targetSize, sourceSize, args, allocate)) return "null";
            } else if (name === "glyph_paint") {
                const [targetStride, maskStride, width, height, alignment, color, opacity, face, hold, levels] = args;
                const table = levels && face === 0 && opacity > 0 ? levels * 256 : 0;
                if (args.length !== 10 || !args.every(Number.isSafeInteger)
                        || width < 1 || height < 1 || targetStride < width * 4 || targetStride % 4
                        || maskStride < width || alignment < 0 || alignment > 3 || color < 0 || color > 0xFFFFFFFF
                        || opacity < -255 || opacity > 255 || !opacity || ![0, 1, 4].includes(face)
                        || ![0, 1].includes(hold) || ![0, 65, 256].includes(levels) || table !== (lookupSize || 0)
                        || (height - 1) * targetStride + width * 4 > targetSize
                        || (height - 1) * maskStride + width > sourceSize) return "null";
                const weights = allocate(table);
                transfer("lookup", weights, table);
                wasm.rpkrkr_pixels_glyph_paint(target, targetStride, source, maskStride, ...args.slice(2), weights);
            } else if (name === "glyph_shadow") {
                const [width, height, radius, level, maximum] = args;
                if (args.length !== 5 || !args.every(Number.isSafeInteger)
                        || width < 1 || height < 1 || radius < 1 || radius >= 128 || ![64, 255].includes(maximum)
                        || level < -2147483648 || level > 2147483647 || width * height !== sourceSize
                        || (width + 2 * radius) * (height + 2 * radius) !== targetSize) return "null";
                wasm.rpkrkr_pixels_glyph_shadow(target, source, ...args);
            } else if (name === "mask") {
                const [targetStride, maskStride, width, height, step, operation] = args;
                const maskBytes = (width - 1) * step + 1;
                if (args.length !== 6 || !args.every(Number.isSafeInteger)
                        || width < 1 || height < 1 || (step !== 1 && step !== 4)
                        || operation < 0 || operation > 2 || targetStride < width * 4 || maskStride < maskBytes
                        || (height - 1) * targetStride + width * 4 > targetSize
                        || (height - 1) * maskStride + maskBytes > sourceSize
                        || typeof wasm.rpkrkr_pixels_mask !== "function") return "null";
                wasm.rpkrkr_pixels_mask(target, targetStride, source, maskStride, width, height, step, operation);
            } else if (name === "convert_alpha" || name === "straight_alpha_for_blit" || name === "flip_horizontal") {
                const [stride, width, height, additive] = args;
                const hasMode = name === "convert_alpha";
                if (args.length !== (hasMode ? 4 : 3) || !args.slice(0, 3).every(Number.isSafeInteger)
                        || (hasMode && typeof additive !== "boolean") || width < 1 || height < 1
                        || stride < width * 4 || (height - 1) * stride + width * 4 > targetSize) return "null";
                wasm["rpkrkr_pixels_" + name](target, ...args);
            } else if (name === "grayscale" || name === "fill") {
                wasm["rpkrkr_pixels_" + name](target, ...args);
            } else if (name === "lightness_rgb") {
                const [stride, width, height, weight] = args;
                if (args.length !== 4 || !args.every(Number.isSafeInteger) || sourceSize !== 768
                        || width < 1 || height < 1 || stride < width * 4 || weight < 0 || weight > 256
                        || (height - 1) * stride + width * 4 > targetSize) return "null";
                wasm.rpkrkr_pixels_lightness_rgb(target, stride, width, height, source, weight);
            } else if (name === "gamma") {
                const [stride, width, height, additive] = args;
                if (sourceSize !== 768) return "null";
                wasm.rpkrkr_pixels_gamma(target, stride, width, height, source, additive);
            } else if (name === "affine") {
                const [width, sourceWidth, rect, matrix, bounds, samples,
                    determinant, flags, mode, opacity, face, report] = args;
                const update = report ? allocate(16) : 0;
                wasm.rpkrkr_pixels_affine(target, width, source, sourceWidth, vector(rect),
                    vector(matrix, true), vector(bounds), vector(samples), determinant, flags,
                    mode, opacity, face, update);
                if (update) {
                    const view = new DataView(wasm.memory.buffer);
                    if (view.getUint32(update + 8, true)) {
                        changed = [0, 4, 8, 12].map(offset => view.getUint32(update + offset, true));
                    }
                }
            } else {
                return "null";
            }
            if (writeBack) transfer("target", target, targetSize, true);
            return JSON.stringify([true, changed]);
        } catch (_error) {
            return "null";
        } finally {
            for (const pointer of allocated) wasm.free(pointer);
        }
    }
    run.optionalOperations = optionalOperations;
    return run;
}

export async function initialize() {
    const response = await fetch(new URL("./rpkrkr-layer-pixels.wasm", import.meta.url));
    if (!response.ok) throw new Error("Could not fetch the layer pixel kernels");
    const { instance } = await WebAssembly.instantiate(await response.arrayBuffer(), {
        wasi_snapshot_preview1: {
            proc_exit(code) { throw new Error("Layer pixel kernels exited: " + code); },
        },
    });
    const wasm = instance.exports;
    wasm._initialize();
    globalThis.rpkrkrLayerPixels = createPixelRunner(wasm);
}
