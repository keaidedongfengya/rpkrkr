/* Desktop TLG5/6 decoder. Keep behavior in sync with rpkrkr/utils/tlg.py.
 *
 * Checked against the format definitions in krkrz visual/LoadTLG.cpp,
 * visual/tvpgl.c, and visual/SaveTLG6.cpp.
 * Packed median prediction uses the KiriKiri implementation credited to
 * Mr. sugi. Copyright (c) W.Dee and contributors. See
 * rpkrkr/utils/rpkrkr-tlg-notices.txt for the redistribution terms.
 */
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#if defined(_WIN32)
#define TLG_EXPORT __declspec(dllexport)
#else
#define TLG_EXPORT __attribute__((visibility("default")))
#endif

typedef struct {
    const uint8_t *data;
    size_t left;
} reader;

static uint32_t u32le(const uint8_t *p)
{
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8)
        | ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

static const uint8_t *take(reader *r, size_t count)
{
    if (count > r->left)
        return NULL;
    const uint8_t *p = r->data;
    r->data += count;
    r->left -= count;
    return p;
}

static inline size_t minimum(size_t a, size_t b)
{
    return a < b ? a : b;
}

/* A flag group describes up to eight literals or dictionary references.
 * The caller owns the window, which TLG5 reuses across channels and blocks.
 */
static int lzss(uint8_t *dst, size_t count, reader in, uint8_t text[4096], size_t *ring)
{
    unsigned flags = 0;
    size_t used = 0;
    size_t write = *ring;
    while (in.left) {
        flags >>= 1;
        if (!(flags & 256u))
            flags = *take(&in, 1) | 0xff00u;
        if (flags & 1u) {
            const uint8_t *pair = take(&in, 2);
            if (!pair)
                return 0;
            size_t read = pair[0] | ((pair[1] & 15u) << 8);
            size_t run = 3u + (pair[1] >> 4);
            if (run == 18u) {
                const uint8_t *extra = take(&in, 1);
                if (!extra)
                    return 0;
                run += *extra;
            }
            if (run > count - used)
                return 0;
            for (size_t i = 0; i < run; ++i) {
                uint8_t value = text[read];
                dst[used++] = value;
                text[write] = value;
                read = (read + 1) & 4095u;
                write = (write + 1) & 4095u;
            }
        } else {
            const uint8_t *literal = take(&in, 1);
            if (!literal || used >= count)
                return 0;
            dst[used++] = *literal;
            text[write] = *literal;
            write = (write + 1) & 4095u;
        }
    }
    *ring = write;
    return used == count;
}

static int decode5(reader in, size_t w, size_t h, unsigned colors, uint8_t *dst)
{
    const uint8_t *height = take(&in, 4);
    if (!height)
        return 0;
    size_t blockheight = minimum(u32le(height), h);
    if (!blockheight)
        blockheight = 1;
    size_t blocks = (h + blockheight - 1) / blockheight;
    if (!take(&in, blocks * 4) || in.left < blocks * colors * 6)
        return 0;

    size_t capacity = blockheight * w;
    uint8_t *buffer = malloc(capacity * colors);
    if (!buffer)
        return 0;
    const uint8_t *plane[4] = {0};
    uint8_t text[4096] = {0};
    size_t ring = 0;
    int ok = 0;
    const uint8_t *upper = NULL;
    for (size_t y = 0; y < h; y += blockheight) {
        size_t rows = minimum(h - y, blockheight);
        size_t count = w * rows;
        for (unsigned c = 0; c < colors; ++c) {
            const uint8_t *header = take(&in, 5);
            if (!header)
                goto done;
            size_t size = u32le(header + 1);
            const uint8_t *source = take(&in, size);
            if (!source)
                goto done;
            if (!header[0]) {
                uint8_t *unpacked = buffer + c * capacity;
                if (!lzss(unpacked, count, (reader){source, size}, text, &ring))
                    goto done;
                plane[c] = unpacked;
            } else {
                if (size != count)
                    goto done;
                plane[c] = source;
            }
        }
        size_t i = 0;
        for (size_t row = 0; row < rows; ++row) {
            unsigned r = 0, g = 0, b = 0, a = 0;
            size_t stride = w * 4;
            for (size_t off = 0; off < stride; off += 4, ++i) {
                unsigned green = plane[1][i];
                r += plane[2][i] + green;
                g += green;
                b += plane[0][i] + green;
                if (upper) {
                    dst[off] = (uint8_t)(r + upper[off]);
                    dst[off + 1] = (uint8_t)(g + upper[off + 1]);
                    dst[off + 2] = (uint8_t)(b + upper[off + 2]);
                } else {
                    dst[off] = (uint8_t)r;
                    dst[off + 1] = (uint8_t)g;
                    dst[off + 2] = (uint8_t)b;
                }
                if (colors == 4) {
                    a += plane[3][i];
                    dst[off + 3] = (uint8_t)(a + (upper ? upper[off + 3] : 0u));
                } else {
                    dst[off + 3] = 255;
                }
            }
            upper = dst;
            dst += stride;
        }
    }
    ok = 1;
done:
    free(buffer);
    return ok;
}

static const uint16_t golomb_counts[4][9] = {
    {3, 7, 15, 27, 63, 108, 223, 448, 130},
    {3, 5, 13, 24, 51, 95, 192, 384, 257},
    {2, 5, 12, 21, 39, 86, 155, 320, 384},
    {2, 3, 9, 18, 33, 61, 129, 258, 511},
};

static void init_golomb(uint8_t golomb[4][1024])
{
    for (size_t n = 0; n < 4; ++n) {
        size_t offset = 0;
        for (unsigned k = 0; k < 9; ++k) {
            size_t count = golomb_counts[n][k];
            memset(golomb[n] + offset, (int)k, count);
            offset += count;
        }
    }
}

/* Read little-endian without assuming alignment or touching the next plane. */
static inline uint32_t window32(reader in, size_t bit_pos)
{
    size_t offset = bit_pos >> 3;
    if (offset >= in.left)
        return 0;
    const uint8_t *p = in.data + offset;
    size_t left = in.left - offset;
    uint32_t word = 0;
    if (left >= 4) {
        word = u32le(p);
    } else {
        for (size_t i = 0; i < left; ++i)
            word |= (uint32_t)p[i] << (8 * i);
    }
    return word >> (bit_pos & 7u);
}

static inline unsigned trailing_zeroes(uint32_t nonzero)
{
#if defined(__GNUC__) || defined(__clang__)
    return (unsigned)__builtin_ctz(nonzero);
#else
    unsigned n = 0;
    while (!(nonzero & 1u)) {
        nonzero >>= 1;
        ++n;
    }
    return n;
#endif
}

static int decode_golomb(reader in, size_t bits, uint32_t *dst, size_t count,
                         unsigned channel, const uint8_t golomb[4][1024])
{
    size_t bit_pos = 1;
    size_t pixel = 0;
    unsigned state = in.data[0] & 1u;
    unsigned a = 0, n = 3;
    unsigned shift = channel * 8;
    while (pixel < count) {
        uint32_t window = window32(in, bit_pos);
        if (!window)
            return 0;
        size_t prefix = trailing_zeroes(window);
        bit_pos += prefix + 1;
        if (bit_pos + prefix > bits)
            return 0;
        size_t base = (size_t)1 << prefix;
        size_t run = base + (window32(in, bit_pos) & (base - 1));
        bit_pos += prefix;
        if (run > count - pixel)
            return 0;
        size_t end = pixel + run;
        if (state) {
            for (; pixel < end; ++pixel) {
                if (a >= 1024)
                    return 0;
                unsigned k = golomb[n][a];
                size_t byte_pos = bit_pos >> 3;
                window = window32(in, bit_pos);
                unsigned quotient;
                if (window) {
                    quotient = trailing_zeroes(window);
                    bit_pos += quotient + 1;
                } else {
                    bit_pos = (byte_pos + 5) * 8;
                    if (bit_pos > bits)
                        return 0;
                    quotient = in.data[byte_pos + 4];
                }
                if (bit_pos + k > bits)
                    return 0;
                unsigned value = (quotient << k) | (window32(in, bit_pos) & ((1u << k) - 1));
                if (value > 254)
                    return 0;
                unsigned magnitude = value >> 1;
                uint32_t component = ((value & 1u) ? magnitude + 1 : 0u - (magnitude + 1)) & 255u;
                if (channel)
                    dst[pixel] |= component << shift;
                else
                    dst[pixel] = component;
                bit_pos += k;
                a += magnitude;
                if (n) {
                    --n;
                } else {
                    a >>= 1;
                    n = 3;
                }
            }
        } else {
            if (!channel)
                memset(dst + pixel, 0, run * sizeof(*dst));
            pixel = end;
        }
        state ^= 1u;
    }
    return 1;
}

/* Prediction and chroma operations on four independent unsigned bytes. */
static inline uint32_t byte_add(uint32_t a, uint32_t b)
{
    uint32_t low = (a & 0x7f7f7f7fu) + (b & 0x7f7f7f7fu);
    return low ^ ((a ^ b) & 0x80808080u);
}

static inline uint32_t byte_average(uint32_t left, uint32_t above)
{
    uint32_t different = left ^ above;
    return (left & above) + ((different & 0xfefefefeu) >> 1) + (different & 0x01010101u);
}

static inline uint32_t byte_gt_mask(uint32_t a, uint32_t b)
{
    uint32_t inv = ~b;
    uint32_t sign = ((a & inv) + (((a ^ inv) >> 1) & 0x7f7f7f7fu)) & 0x80808080u;
    return ((sign >> 7) + 0x7f7f7f7fu) ^ 0x7f7f7f7fu;
}

static inline uint32_t byte_median(uint32_t left, uint32_t above, uint32_t upper_left)
{
    uint32_t diff = (left ^ above) & byte_gt_mask(left, above);
    uint32_t low = left ^ diff, high = above ^ diff;
    uint32_t below = byte_gt_mask(low, upper_left);
    uint32_t over = byte_gt_mask(upper_left, high);
    uint32_t between = ~(below | over);
    return (over & low) | (below & high)
        | ((high & between) - (upper_left & between) + (low & between));
}

/* For each filter, three rows give the weights of B, G, R in the new B, G, R. */
static const uint8_t chroma[16][3][3] = {
    {{1, 0, 0}, {0, 1, 0}, {0, 0, 1}},
    {{1, 1, 0}, {0, 1, 0}, {0, 1, 1}},
    {{1, 0, 0}, {1, 1, 0}, {1, 1, 1}},
    {{1, 1, 1}, {0, 1, 1}, {0, 0, 1}},
    {{1, 0, 1}, {1, 1, 1}, {1, 1, 2}},
    {{1, 0, 1}, {1, 1, 1}, {0, 0, 1}},
    {{1, 1, 0}, {0, 1, 0}, {0, 0, 1}},
    {{1, 0, 0}, {1, 1, 0}, {0, 0, 1}},
    {{1, 0, 0}, {0, 1, 0}, {0, 1, 1}},
    {{2, 1, 1}, {1, 1, 1}, {1, 0, 1}},
    {{1, 0, 1}, {0, 1, 1}, {0, 0, 1}},
    {{1, 0, 0}, {1, 1, 0}, {1, 0, 1}},
    {{1, 0, 0}, {1, 1, 1}, {1, 0, 1}},
    {{1, 1, 0}, {1, 2, 1}, {1, 1, 1}},
    {{1, 1, 1}, {0, 1, 1}, {1, 1, 2}},
    {{1, 0, 0}, {2, 1, 0}, {2, 0, 1}},
};

static void decode_line(size_t w, size_t rows, size_t row, uint32_t initial,
                        const uint8_t *filters, const uint32_t *residual,
                        const uint32_t *upper, uint32_t *current, uint8_t *dst)
{
    uint32_t p = initial, up = initial;
    for (size_t col = 0, block = 0; col < w; col += 8, ++block) {
        size_t count = minimum(w - col, 8);
        size_t stored_row = block & 1u ? rows - 1 - row : row;
        const uint32_t *values = residual + rows * col + stored_row * count;
        unsigned filter = filters[block];
        const uint8_t (*coeff)[3] = chroma[filter >> 1];
        for (size_t i = 0; i < count; ++i) {
            uint32_t v = values[row & 1u ? count - 1 - i : i];
            if (filter >= 2) {
                unsigned b = v & 255u, g = (v >> 8) & 255u, r = (v >> 16) & 255u;
                unsigned blue = coeff[0][0] * b + coeff[0][1] * g + coeff[0][2] * r;
                unsigned green = coeff[1][0] * b + coeff[1][1] * g + coeff[1][2] * r;
                unsigned red = coeff[2][0] * b + coeff[2][1] * g + coeff[2][2] * r;
                v = (v & 0xff000000u) | ((red & 255u) << 16) | ((green & 255u) << 8) | (blue & 255u);
            }
            size_t x = col + i;
            uint32_t u = upper[x];
            uint32_t prediction = (filter & 1u) ? byte_average(p, u) : byte_median(p, u, up);
            p = byte_add(prediction, v);
            up = u;
            current[x] = p;
            dst[4 * x] = (uint8_t)(p >> 16);
            dst[4 * x + 1] = (uint8_t)(p >> 8);
            dst[4 * x + 2] = (uint8_t)p;
            dst[4 * x + 3] = (uint8_t)(p >> 24);
        }
    }
}

static int decode6(reader in, size_t w, size_t h, unsigned colors, uint8_t *dst)
{
    const uint8_t *header = take(&in, 8);
    if (!header)
        return 0;
    uint32_t max_bits = u32le(header);
    size_t filter_size = u32le(header + 4);
    const uint8_t *compressed_filters = take(&in, filter_size);
    size_t w_blocks = (w + 7) / 8, h_blocks = (h + 7) / 8;
    if (!max_bits || !compressed_filters || in.left < 5 * colors * h_blocks)
        return 0;
    size_t filter_count = w_blocks * h_blocks;
    uint8_t *filters = malloc(filter_count);
    uint32_t *buffer = malloc(w * (2 + minimum(h, 8)) * sizeof(*buffer));
    int ok = 0;
    if (!filters || !buffer)
        goto done;

    uint8_t text[4096];
    for (unsigned i = 0; i < 32; ++i) {
        for (unsigned j = 0; j < 16; ++j) {
            memset(text + (i * 16 + j) * 8, (int)i, 4);
            memset(text + (i * 16 + j) * 8 + 4, (int)j, 4);
        }
    }
    size_t ring = 0;
    if (!lzss(filters, filter_count, (reader){compressed_filters, filter_size}, text, &ring))
        goto done;
    for (size_t i = 0; i < filter_count; ++i)
        if (filters[i] >= 32)
            goto done;

    uint32_t initial = colors == 3 ? 0xff000000u : 0;
    uint32_t *upper = buffer, *row = buffer + w, *residual = buffer + w * 2;
    for (size_t x = 0; x < w; ++x)
        upper[x] = initial;
    uint8_t golomb[4][1024];
    init_golomb(golomb);
    for (size_t y = 0; y < h; y += 8) {
        size_t rows = minimum(h - y, 8);
        for (unsigned c = 0; c < colors; ++c) {
            const uint8_t *length = take(&in, 4);
            if (!length)
                goto done;
            uint32_t bits = u32le(length);
            if (!bits || bits > max_bits || bits >> 30)
                goto done;
            size_t bytes = (bits + 7) / 8;
            const uint8_t *plane = take(&in, bytes);
            if (!plane || !decode_golomb((reader){plane, bytes}, bits, residual, w * rows, c, golomb))
                goto done;
        }
        const uint8_t *group_filters = filters + (y / 8) * w_blocks;
        for (size_t i = 0; i < rows; ++i) {
            decode_line(w, rows, i, initial, group_filters, residual, upper, row, dst);
            uint32_t *tmp = upper;
            upper = row;
            row = tmp;
            dst += w * 4;
        }
    }
    ok = 1;
done:
    free(buffer);
    free(filters);
    return ok;
}

TLG_EXPORT unsigned rpkrkr_tlg_abi(void)
{
    return 1;
}

/* Dimensions and data offset are parsed by the common Python header reader.
 * The caller owns both buffers. A return of zero means no usable pixels.
 */
TLG_EXPORT int rpkrkr_tlg_decode(const uint8_t *data, size_t size, size_t offset,
                                 unsigned version, unsigned width, unsigned height,
                                 unsigned colors, uint8_t *output, size_t output_size)
{
    if (!data || !output || offset > size || !width || !height
        || width > 16384u || height > 16384u || output_size != (size_t)width * height * 4)
        return 0;
    reader input = {data + offset, size - offset};
    if (version == 5 && (colors == 3 || colors == 4))
        return decode5(input, width, height, colors, output);
    if (version == 6 && (colors == 1 || colors == 3 || colors == 4))
        return decode6(input, width, height, colors, output);
    return 0;
}
