/*
 * AJPM/AlphaMovie packet decoder.
 *
 * The packet layout and entropy reconstruction were reimplemented in C from
 * format research and checked against the krkrz_rs implementation. The IDCT
 * follows the integer transform used by jpeg-decoder 0.3.2 (MIT), itself based
 * on stb_image. Keep the corresponding notices in docs/alphamovie-third-party-notices.txt.
 */
#include "alphamovie_decoder.h"

#include <limits.h>
#if __STDC_HOSTED__
#include <stdlib.h>
#include <string.h>
#else
/* The iOS cross-build emits an object without an Apple SDK. Xcode resolves
 * these standard C symbols against the platform library at app link time. */
void *calloc(size_t count, size_t size);
void free(void *pointer);
void *memcpy(void *destination, const void *source, size_t size);
int memcmp(const void *left, const void *right, size_t size);
#endif

#define MAX_PIXELS ((uint64_t)64 * 1024 * 1024)
#define MAX_PACKETS 1000000u

typedef struct {
    uint32_t sequence;
    int16_t left;
    int16_t top;
    uint16_t width;
    uint16_t height;
    size_t alpha_offset;
    size_t alpha_size;
    size_t entropy_offset;
    size_t entropy_size;
} packet_index;

struct rpkrkr_amv_movie {
    const uint8_t *data;
    size_t data_size;
    rpkrkr_amv_info info;
    uint8_t quantization[3][64];
    packet_index *packets;
};

typedef struct {
    const uint8_t *data;
    size_t size;
    size_t bit_position;
} bit_reader;

static const uint8_t zigzag[64] = {
    0, 1, 8, 16, 9, 2, 3, 10, 17, 24, 32, 25, 18, 11, 4, 5,
    12, 19, 26, 33, 40, 48, 41, 34, 27, 20, 13, 6, 7, 14, 21,
    28, 35, 42, 49, 56, 57, 50, 43, 36, 29, 22, 15, 23, 30,
    37, 44, 51, 58, 59, 52, 45, 38, 31, 39, 46, 53, 60, 61,
    54, 47, 55, 62, 63
};

static const uint8_t luma_dc_lengths[16] = {
    0, 1, 5, 1, 1, 1, 1, 1, 1, 0, 0, 0, 0, 0, 0, 0
};
static const uint8_t luma_dc_values[12] = {
    0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11
};
static const uint8_t chroma_dc_lengths[16] = {
    0, 3, 1, 1, 1, 1, 1, 1, 1, 1, 1, 0, 0, 0, 0, 0
};
static const uint8_t chroma_dc_values[12] = {
    0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11
};
static const uint8_t luma_ac_lengths[16] = {
    0, 2, 1, 3, 3, 2, 4, 3, 5, 5, 4, 4, 0, 0, 1, 125
};
static const uint8_t luma_ac_values[162] = {
    0x01,0x02,0x03,0x00,0x04,0x11,0x05,0x12,0x21,0x31,0x41,0x06,0x13,0x51,0x61,0x07,
    0x22,0x71,0x14,0x32,0x81,0x91,0xa1,0x08,0x23,0x42,0xb1,0xc1,0x15,0x52,0xd1,0xf0,
    0x24,0x33,0x62,0x72,0x82,0x09,0x0a,0x16,0x17,0x18,0x19,0x1a,0x25,0x26,0x27,0x28,
    0x29,0x2a,0x34,0x35,0x36,0x37,0x38,0x39,0x3a,0x43,0x44,0x45,0x46,0x47,0x48,0x49,
    0x4a,0x53,0x54,0x55,0x56,0x57,0x58,0x59,0x5a,0x63,0x64,0x65,0x66,0x67,0x68,0x69,
    0x6a,0x73,0x74,0x75,0x76,0x77,0x78,0x79,0x7a,0x83,0x84,0x85,0x86,0x87,0x88,0x89,
    0x8a,0x92,0x93,0x94,0x95,0x96,0x97,0x98,0x99,0x9a,0xa2,0xa3,0xa4,0xa5,0xa6,0xa7,
    0xa8,0xa9,0xaa,0xb2,0xb3,0xb4,0xb5,0xb6,0xb7,0xb8,0xb9,0xba,0xc2,0xc3,0xc4,0xc5,
    0xc6,0xc7,0xc8,0xc9,0xca,0xd2,0xd3,0xd4,0xd5,0xd6,0xd7,0xd8,0xd9,0xda,0xe1,0xe2,
    0xe3,0xe4,0xe5,0xe6,0xe7,0xe8,0xe9,0xea,0xf1,0xf2,0xf3,0xf4,0xf5,0xf6,0xf7,0xf8,
    0xf9,0xfa
};
static const uint8_t chroma_ac_lengths[16] = {
    0, 2, 1, 2, 4, 4, 3, 4, 7, 5, 4, 4, 0, 1, 2, 119
};
static const uint8_t chroma_ac_values[162] = {
    0x00,0x01,0x02,0x03,0x11,0x04,0x05,0x21,0x31,0x06,0x12,0x41,0x51,0x07,0x61,0x71,
    0x13,0x22,0x32,0x81,0x08,0x14,0x42,0x91,0xa1,0xb1,0xc1,0x09,0x23,0x33,0x52,0xf0,
    0x15,0x62,0x72,0xd1,0x0a,0x16,0x24,0x34,0xe1,0x25,0xf1,0x17,0x18,0x19,0x1a,0x26,
    0x27,0x28,0x29,0x2a,0x35,0x36,0x37,0x38,0x39,0x3a,0x43,0x44,0x45,0x46,0x47,0x48,
    0x49,0x4a,0x53,0x54,0x55,0x56,0x57,0x58,0x59,0x5a,0x63,0x64,0x65,0x66,0x67,0x68,
    0x69,0x6a,0x73,0x74,0x75,0x76,0x77,0x78,0x79,0x7a,0x82,0x83,0x84,0x85,0x86,0x87,
    0x88,0x89,0x8a,0x92,0x93,0x94,0x95,0x96,0x97,0x98,0x99,0x9a,0xa2,0xa3,0xa4,0xa5,
    0xa6,0xa7,0xa8,0xa9,0xaa,0xb2,0xb3,0xb4,0xb5,0xb6,0xb7,0xb8,0xb9,0xba,0xc2,0xc3,
    0xc4,0xc5,0xc6,0xc7,0xc8,0xc9,0xca,0xd2,0xd3,0xd4,0xd5,0xd6,0xd7,0xd8,0xd9,0xda,
    0xe2,0xe3,0xe4,0xe5,0xe6,0xe7,0xe8,0xe9,0xea,0xf2,0xf3,0xf4,0xf5,0xf6,0xf7,0xf8,
    0xf9,0xfa
};

static uint16_t read_u16(const uint8_t *p) {
    return (uint16_t)(p[0] | ((uint16_t)p[1] << 8));
}

static int16_t read_i16(const uint8_t *p) {
    uint16_t raw = read_u16(p);
    int32_t value = raw <= INT16_MAX ? (int32_t)raw : (int32_t)raw - 65536;
    return (int16_t)value;
}

static uint32_t read_u32(const uint8_t *p) {
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8)
         | ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

static int fail(int *error_code, int code) {
    if (error_code != NULL) {
        *error_code = code;
    }
    return 0;
}

static int packet_header(const uint8_t *data, size_t data_size, size_t offset,
                         uint32_t alpha_encoding, packet_index *packet,
                         size_t *next_offset) {
    size_t payload;
    size_t packet_size;
    size_t cursor;
    uint32_t alpha_size = 0;

    if (offset > data_size || data_size - offset < 8) {
        return RPKRKR_AMV_FRAME_READ_ERROR;
    }
    if (memcmp(data + offset, "FRAM", 4) != 0) {
        return RPKRKR_AMV_INVALID_PACKET;
    }
    packet_size = (size_t)read_u32(data + offset + 4);
    payload = offset + 8;
    if (packet_size < 12) {
        return RPKRKR_AMV_INVALID_PACKET;
    }
    if (packet_size > data_size - payload) {
        return RPKRKR_AMV_FRAME_READ_ERROR;
    }
    cursor = payload;
    if (packet != NULL) {
        packet->sequence = read_u32(data + cursor);
        packet->left = read_i16(data + cursor + 4);
        packet->top = read_i16(data + cursor + 6);
    }
    uint16_t width = read_u16(data + cursor + 8);
    uint16_t height = read_u16(data + cursor + 10);
    cursor += 12;

    if ((width == 0) != (height == 0)
            || (width != 0 && ((width & 15) != 0 || (height & 15) != 0))
            || (uint64_t)width * height > MAX_PIXELS) {
        return RPKRKR_AMV_INVALID_PACKET;
    }
    if (alpha_encoding == 2) {
        if (cursor > payload + packet_size || payload + packet_size - cursor < 4) {
            return RPKRKR_AMV_INVALID_PACKET;
        }
        alpha_size = read_u32(data + cursor);
        cursor += 4;
        if ((size_t)alpha_size > payload + packet_size - cursor) {
            return RPKRKR_AMV_INVALID_PACKET;
        }
        if (packet != NULL) {
            packet->alpha_offset = cursor;
            packet->alpha_size = alpha_size;
        }
        cursor += alpha_size;
    }
    if (packet != NULL) {
        packet->width = width;
        packet->height = height;
        packet->entropy_offset = cursor;
        packet->entropy_size = payload + packet_size - cursor;
    }
    *next_offset = payload + packet_size;
    return RPKRKR_AMV_OK;
}

RPKRKR_AMV_API rpkrkr_amv_movie *rpkrkr_amv_open(
        const uint8_t *data, size_t data_size, int *error_code) {
    uint32_t header_size;
    uint32_t alpha_encoding;
    uint32_t frame_count;
    uint32_t fps_scale;
    uint32_t fps_rate;
    uint16_t width;
    uint16_t height;
    size_t cursor;
    uint32_t packet_count = 0;
    rpkrkr_amv_movie *movie;

    if (error_code != NULL) {
        *error_code = RPKRKR_AMV_OK;
    }
    if (data == NULL) {
        fail(error_code, RPKRKR_AMV_INVALID_ARGUMENT);
        return NULL;
    }
    if (data_size < 40) {
        fail(error_code, RPKRKR_AMV_FILE_READ_ERROR);
        return NULL;
    }
    if (memcmp(data, "AJPM", 4) != 0) {
        fail(error_code, RPKRKR_AMV_INVALID_SIGNATURE);
        return NULL;
    }
    if ((uint64_t)read_u32(data + 4) != data_size) {
        fail(error_code, RPKRKR_AMV_INVALID_HEADER);
        return NULL;
    }
    if (read_u32(data + 8) != 0) {
        fail(error_code, RPKRKR_AMV_INVALID_REVISION);
        return NULL;
    }
    header_size = read_u32(data + 12);
    frame_count = read_u32(data + 20);
    fps_scale = read_u32(data + 24);
    fps_rate = read_u32(data + 28);
    width = read_u16(data + 32);
    height = read_u16(data + 34);
    if ((data[36] & 1) != 0) {
        alpha_encoding = 1;
    } else if ((data[36] & 2) != 0) {
        alpha_encoding = 2;
    } else {
        fail(error_code, RPKRKR_AMV_INVALID_ATTRIBUTE);
        return NULL;
    }
    if (header_size != (alpha_encoding == 1 ? 232u : 168u)) {
        fail(error_code, RPKRKR_AMV_INVALID_QUANTIZATION);
        return NULL;
    }
    if (data_size < header_size) {
        fail(error_code, RPKRKR_AMV_FILE_READ_ERROR);
        return NULL;
    }
    if (fps_scale == 0 || fps_rate == 0) {
        fail(error_code, RPKRKR_AMV_INVALID_FRAME_RATE);
        return NULL;
    }
    if (frame_count == 0) {
        fail(error_code, RPKRKR_AMV_INVALID_FRAME_COUNT);
        return NULL;
    }
    if (width == 0 || height == 0 || (uint64_t)width * height > MAX_PIXELS) {
        fail(error_code, RPKRKR_AMV_INVALID_DIMENSIONS);
        return NULL;
    }

    cursor = header_size;
    while (cursor < data_size) {
        size_t next_offset = 0;
        int result = packet_header(data, data_size, cursor, alpha_encoding,
                                   NULL, &next_offset);
        if (result != RPKRKR_AMV_OK) {
            fail(error_code, result);
            return NULL;
        }
        if (packet_count == MAX_PACKETS) {
            fail(error_code, RPKRKR_AMV_INVALID_PACKET);
            return NULL;
        }
        ++packet_count;
        cursor = next_offset;
    }
    if (packet_count == 0) {
        fail(error_code, RPKRKR_AMV_INVALID_PACKET);
        return NULL;
    }

    movie = (rpkrkr_amv_movie *)calloc(1, sizeof(*movie));
    if (movie == NULL) {
        fail(error_code, RPKRKR_AMV_OUT_OF_MEMORY);
        return NULL;
    }
    movie->packets = (packet_index *)calloc(packet_count, sizeof(*movie->packets));
    if (movie->packets == NULL) {
        free(movie);
        fail(error_code, RPKRKR_AMV_OUT_OF_MEMORY);
        return NULL;
    }
    movie->data = data;
    movie->data_size = data_size;
    movie->info.frame_count = frame_count;
    movie->info.fps_scale = fps_scale;
    movie->info.fps_rate = fps_rate;
    movie->info.width = width;
    movie->info.height = height;
    movie->info.alpha_encoding = (uint8_t)alpha_encoding;
    movie->info.packet_count = packet_count;
    memcpy(movie->quantization, data + 40, (alpha_encoding == 1 ? 3u : 2u) * 64u);

    cursor = header_size;
    for (uint32_t index = 0; index < packet_count; ++index) {
        size_t next_offset = 0;
        int result = packet_header(data, data_size, cursor, alpha_encoding,
                                   &movie->packets[index], &next_offset);
        if (result != RPKRKR_AMV_OK) {
            free(movie->packets);
            free(movie);
            fail(error_code, result);
            return NULL;
        }
        cursor = next_offset;
    }
    return movie;
}

RPKRKR_AMV_API void rpkrkr_amv_close(rpkrkr_amv_movie *movie) {
    if (movie != NULL) {
        free(movie->packets);
        free(movie);
    }
}

RPKRKR_AMV_API int rpkrkr_amv_get_info(
        const rpkrkr_amv_movie *movie, rpkrkr_amv_info *info) {
    if (movie == NULL || info == NULL) {
        return RPKRKR_AMV_INVALID_ARGUMENT;
    }
    *info = movie->info;
    return RPKRKR_AMV_OK;
}

RPKRKR_AMV_API int rpkrkr_amv_get_packet(
        const rpkrkr_amv_movie *movie, uint32_t index, rpkrkr_amv_packet *packet) {
    const packet_index *source;
    if (movie == NULL || packet == NULL || index >= movie->info.packet_count) {
        return RPKRKR_AMV_INVALID_ARGUMENT;
    }
    source = &movie->packets[index];
    packet->sequence = source->sequence;
    packet->left = source->left;
    packet->top = source->top;
    packet->width = source->width;
    packet->height = source->height;
    packet->alpha_offset = source->alpha_offset;
    packet->alpha_size = source->alpha_size;
    packet->entropy_offset = source->entropy_offset;
    packet->entropy_size = source->entropy_size;
    return RPKRKR_AMV_OK;
}

static int read_bits(bit_reader *reader, unsigned count, uint32_t *value) {
    uint32_t result = 0;
    size_t total_bits;
    if (count > 16 || reader->size > SIZE_MAX / 8) {
        return RPKRKR_AMV_TRUNCATED_ENTROPY;
    }
    total_bits = reader->size * 8;
    if (reader->bit_position > total_bits || count > total_bits - reader->bit_position) {
        return RPKRKR_AMV_TRUNCATED_ENTROPY;
    }
    for (unsigned i = 0; i < count; ++i) {
        size_t position = reader->bit_position++;
        result = (result << 1) | ((reader->data[position / 8] >> (7 - position % 8)) & 1);
    }
    *value = result;
    return RPKRKR_AMV_OK;
}

static int read_signed(bit_reader *reader, unsigned count, int32_t *value) {
    uint32_t raw;
    int result;
    if (count == 0) {
        *value = 0;
        return RPKRKR_AMV_OK;
    }
    if (count > 11) {
        return RPKRKR_AMV_INVALID_COEFFICIENT;
    }
    result = read_bits(reader, count, &raw);
    if (result != RPKRKR_AMV_OK) {
        return result;
    }
    *value = raw < (1u << (count - 1))
        ? (int32_t)raw - (int32_t)((1u << count) - 1u)
        : (int32_t)raw;
    return RPKRKR_AMV_OK;
}

static int huffman_symbol(bit_reader *reader, const uint8_t lengths[16],
                          const uint8_t *values, size_t value_count,
                          uint8_t *symbol) {
    int32_t code = 0;
    int32_t first = 0;
    size_t index = 0;
    for (size_t length = 0; length < 16; ++length) {
        uint32_t bit;
        int result = read_bits(reader, 1, &bit);
        if (result != RPKRKR_AMV_OK) {
            return result;
        }
        code = (code << 1) | (int32_t)bit;
        if (code >= first && code < first + lengths[length]) {
            size_t value_index = index + (size_t)(code - first);
            if (value_index >= value_count) {
                return RPKRKR_AMV_INVALID_HUFFMAN;
            }
            *symbol = values[value_index];
            return RPKRKR_AMV_OK;
        }
        index += lengths[length];
        first = (first + lengths[length]) << 1;
    }
    return RPKRKR_AMV_INVALID_HUFFMAN;
}

static int32_t from_bits(uint32_t bits) {
    int32_t value;
    memcpy(&value, &bits, sizeof(value));
    return value;
}

static uint32_t wrap_add(uint32_t a, uint32_t b) { return a + b; }
static uint32_t wrap_sub(uint32_t a, uint32_t b) { return a - b; }
static uint32_t wrap_mul(uint32_t a, uint32_t b) { return a * b; }
static uint32_t wrap_left(uint32_t a, unsigned shift) { return a << shift; }

static uint32_t wrap_asr(uint32_t bits, unsigned shift) {
    if (shift == 0) {
        return bits;
    }
    if ((bits & 0x80000000u) == 0) {
        return bits >> shift;
    }
    return (bits >> shift) | (~0u << (32 - shift));
}

static uint32_t fixed_constant(float value) {
    return (uint32_t)(int32_t)(value * 4096.0f + 0.5f);
}

typedef struct {
    uint32_t even[4];
    uint32_t odd[4];
} idct_kernel;

static void kernel_x(const uint32_t s[4], int32_t scale, uint32_t out[4]) {
    uint32_t p1 = wrap_mul(wrap_add(s[1], s[3]), fixed_constant(0.5411961f));
    uint32_t t2 = wrap_add(p1, wrap_mul(s[3], fixed_constant(-1.847759065f)));
    uint32_t t3 = wrap_add(p1, wrap_mul(s[1], fixed_constant(0.765366865f)));
    uint32_t t0 = wrap_left(wrap_add(s[0], s[2]), 12);
    uint32_t t1 = wrap_left(wrap_sub(s[0], s[2]), 12);
    uint32_t x0 = wrap_add(t0, t3);
    uint32_t x3 = wrap_sub(t0, t3);
    uint32_t x1 = wrap_add(t1, t2);
    uint32_t x2 = wrap_sub(t1, t2);
    uint32_t bias = (uint32_t)scale;
    out[0] = wrap_add(x0, bias);
    out[1] = wrap_add(x1, bias);
    out[2] = wrap_add(x2, bias);
    out[3] = wrap_add(x3, bias);
}

static void kernel_t(const uint32_t s[4], uint32_t out[4]) {
    uint32_t t0 = s[3], t1 = s[2], t2 = s[1], t3 = s[0];
    uint32_t p3 = wrap_add(t0, t2);
    uint32_t p4 = wrap_add(t1, t3);
    uint32_t p1 = wrap_add(t0, t3);
    uint32_t p2 = wrap_add(t1, t2);
    uint32_t p5 = wrap_mul(wrap_add(p3, p4), fixed_constant(1.175875602f));
    t0 = wrap_mul(t0, fixed_constant(0.298631336f));
    t1 = wrap_mul(t1, fixed_constant(2.053119869f));
    t2 = wrap_mul(t2, fixed_constant(3.072711026f));
    t3 = wrap_mul(t3, fixed_constant(1.501321110f));
    p1 = wrap_add(p5, wrap_mul(p1, fixed_constant(-0.899976223f)));
    p2 = wrap_add(p5, wrap_mul(p2, fixed_constant(-2.562915447f)));
    p3 = wrap_mul(p3, fixed_constant(-1.961570560f));
    p4 = wrap_mul(p4, fixed_constant(-0.390180644f));
    t3 = wrap_add(t3, wrap_add(p1, p4));
    t2 = wrap_add(t2, wrap_add(p2, p3));
    t1 = wrap_add(t1, wrap_add(p2, p4));
    t0 = wrap_add(t0, wrap_add(p1, p3));
    out[0] = t0;
    out[1] = t1;
    out[2] = t2;
    out[3] = t3;
}

static void kernel(const uint32_t s[8], int32_t scale, idct_kernel *out) {
    uint32_t even[4] = {s[0], s[2], s[4], s[6]};
    uint32_t odd[4] = {s[1], s[3], s[5], s[7]};
    kernel_x(even, scale, out->even);
    kernel_t(odd, out->odd);
}

static uint8_t clamp_sample(uint32_t bits) {
    int32_t value = from_bits(bits);
    if (value < 0) return 0;
    if (value > 255) return 255;
    return (uint8_t)value;
}

static void idct_block(const int16_t coefficients[64], const uint8_t quant[64],
                       uint8_t output[64]) {
    uint32_t temp[64];
    const int32_t output_bias = 65536 + (128 << 17);

    for (size_t column = 0; column < 8; ++column) {
        int ac = 0;
        for (size_t row = 1; row < 8; ++row) {
            ac |= coefficients[row * 8 + column];
        }
        if (ac == 0) {
            uint32_t dc = wrap_left((uint32_t)((int32_t)coefficients[column] * quant[column]), 2);
            for (size_t row = 0; row < 8; ++row) {
                temp[row * 8 + column] = dc;
            }
        } else {
            uint32_t s[8];
            idct_kernel values;
            for (size_t row = 0; row < 8; ++row) {
                s[row] = (uint32_t)((int32_t)coefficients[row * 8 + column]
                                    * quant[row * 8 + column]);
            }
            kernel(s, 512, &values);
            temp[column] = wrap_asr(wrap_add(values.even[0], values.odd[3]), 10);
            temp[56 + column] = wrap_asr(wrap_sub(values.even[0], values.odd[3]), 10);
            temp[8 + column] = wrap_asr(wrap_add(values.even[1], values.odd[2]), 10);
            temp[48 + column] = wrap_asr(wrap_sub(values.even[1], values.odd[2]), 10);
            temp[16 + column] = wrap_asr(wrap_add(values.even[2], values.odd[1]), 10);
            temp[40 + column] = wrap_asr(wrap_sub(values.even[2], values.odd[1]), 10);
            temp[24 + column] = wrap_asr(wrap_add(values.even[3], values.odd[0]), 10);
            temp[32 + column] = wrap_asr(wrap_sub(values.even[3], values.odd[0]), 10);
        }
    }

    for (size_t row = 0; row < 8; ++row) {
        uint32_t *values = temp + row * 8;
        int ac = 0;
        for (size_t column = 1; column < 8; ++column) {
            ac |= (int32_t)values[column];
        }
        if (ac == 0) {
            uint32_t value = wrap_asr(wrap_add(wrap_add(wrap_left(values[0], 12),
                                                       (uint32_t)output_bias), 0), 17);
            for (size_t column = 0; column < 8; ++column) {
                output[row * 8 + column] = clamp_sample(value);
            }
        } else {
            idct_kernel transformed;
            kernel(values, output_bias, &transformed);
            output[row * 8 + 0] = clamp_sample(wrap_asr(wrap_add(transformed.even[0], transformed.odd[3]), 17));
            output[row * 8 + 7] = clamp_sample(wrap_asr(wrap_sub(transformed.even[0], transformed.odd[3]), 17));
            output[row * 8 + 1] = clamp_sample(wrap_asr(wrap_add(transformed.even[1], transformed.odd[2]), 17));
            output[row * 8 + 6] = clamp_sample(wrap_asr(wrap_sub(transformed.even[1], transformed.odd[2]), 17));
            output[row * 8 + 2] = clamp_sample(wrap_asr(wrap_add(transformed.even[2], transformed.odd[1]), 17));
            output[row * 8 + 5] = clamp_sample(wrap_asr(wrap_sub(transformed.even[2], transformed.odd[1]), 17));
            output[row * 8 + 3] = clamp_sample(wrap_asr(wrap_add(transformed.even[3], transformed.odd[0]), 17));
            output[row * 8 + 4] = clamp_sample(wrap_asr(wrap_sub(transformed.even[3], transformed.odd[0]), 17));
        }
    }
}

static int decode_block(bit_reader *reader, int chroma, int32_t *predictor,
                        const uint8_t quant[64], uint8_t output[64]) {
    const uint8_t *dc_lengths = chroma ? chroma_dc_lengths : luma_dc_lengths;
    const uint8_t *dc_values = chroma ? chroma_dc_values : luma_dc_values;
    const uint8_t *ac_lengths = chroma ? chroma_ac_lengths : luma_ac_lengths;
    const uint8_t *ac_values = chroma ? chroma_ac_values : luma_ac_values;
    int16_t coefficients[64] = {0};
    uint8_t category;
    int32_t difference;
    int result;
    size_t index = 1;

    result = huffman_symbol(reader, dc_lengths, dc_values, 12, &category);
    if (result != RPKRKR_AMV_OK) return result;
    result = read_signed(reader, category, &difference);
    if (result != RPKRKR_AMV_OK) return result;
    if ((difference > 0 && *predictor > INT32_MAX - difference)
            || (difference < 0 && *predictor < INT32_MIN - difference)) {
        return RPKRKR_AMV_INVALID_COEFFICIENT;
    }
    *predictor += difference;
    if (*predictor < INT16_MIN || *predictor > INT16_MAX) {
        return RPKRKR_AMV_INVALID_COEFFICIENT;
    }
    coefficients[0] = (int16_t)*predictor;

    while (index < 64) {
        uint8_t symbol;
        result = huffman_symbol(reader, ac_lengths, ac_values, 162, &symbol);
        if (result != RPKRKR_AMV_OK) return result;
        if (symbol == 0) break;
        if (symbol == 0xf0) {
            index += 16;
            if (index > 64) return RPKRKR_AMV_INVALID_COEFFICIENT;
            continue;
        }
        index += symbol >> 4;
        if (index >= 64 || (symbol & 15) == 0) {
            return RPKRKR_AMV_INVALID_COEFFICIENT;
        }
        result = read_signed(reader, symbol & 15, &difference);
        if (result != RPKRKR_AMV_OK) return result;
        coefficients[zigzag[index]] = (int16_t)difference;
        ++index;
    }
    idct_block(coefficients, quant, output);
    return RPKRKR_AMV_OK;
}

static uint8_t color_sample(double value) {
    if (value <= -0.5) return 0;
    if (value >= 254.5) return 255;
    if (value <= 0.0) return 0;
    return (uint8_t)(int)(value + 0.5);
}

RPKRKR_AMV_API int rpkrkr_amv_decode_packet(
        const rpkrkr_amv_movie *movie, uint32_t index,
        const uint8_t *deflate_alpha, size_t deflate_alpha_size,
        uint8_t *rgba, size_t rgba_size) {
    const packet_index *packet;
    size_t width;
    size_t height;
    size_t pixels;
    bit_reader reader;
    int32_t chroma_predictor = 0;
    int32_t luma_predictor = 0;

    if (movie == NULL || index >= movie->info.packet_count) {
        return RPKRKR_AMV_INVALID_ARGUMENT;
    }
    packet = &movie->packets[index];
    width = packet->width;
    height = packet->height;
    if (width == 0) {
        return RPKRKR_AMV_EMPTY_PACKET;
    }
    pixels = width * height;
    if (rgba == NULL || pixels > SIZE_MAX / 4 || rgba_size != pixels * 4) {
        return RPKRKR_AMV_INVALID_ARGUMENT;
    }
    if (movie->info.alpha_encoding == 2
            && (deflate_alpha == NULL || deflate_alpha_size != pixels)) {
        return RPKRKR_AMV_INVALID_ALPHA;
    }
    reader.data = movie->data + packet->entropy_offset;
    reader.size = packet->entropy_size;
    reader.bit_position = 0;

    for (size_t macro_y = 0; macro_y < height; macro_y += 16) {
        for (size_t macro_x = 0; macro_x < width; macro_x += 16) {
            uint8_t cb[64], cr[64], y_blocks[4][64], alpha_blocks[4][64];
            int result = decode_block(&reader, 1, &chroma_predictor,
                                      movie->quantization[1], cb);
            if (result != RPKRKR_AMV_OK) return result;
            result = decode_block(&reader, 1, &chroma_predictor,
                                  movie->quantization[1], cr);
            if (result != RPKRKR_AMV_OK) return result;
            for (size_t block = 0; block < 4; ++block) {
                result = decode_block(&reader, 0, &luma_predictor,
                                      movie->quantization[0], y_blocks[block]);
                if (result != RPKRKR_AMV_OK) return result;
            }
            if (movie->info.alpha_encoding == 1) {
                for (size_t block = 0; block < 4; ++block) {
                    result = decode_block(&reader, 0, &luma_predictor,
                                          movie->quantization[2], alpha_blocks[block]);
                    if (result != RPKRKR_AMV_OK) return result;
                }
            }
            for (size_t y = 0; y < 16; ++y) {
                for (size_t x = 0; x < 16; ++x) {
                    size_t block = (y / 8) * 2 + x / 8;
                    size_t at = (y % 8) * 8 + x % 8;
                    size_t pixel = (macro_y + y) * width + macro_x + x;
                    double yy = y_blocks[block][at];
                    double u = (double)cb[(y / 2) * 8 + x / 2] - 128.0;
                    double v = (double)cr[(y / 2) * 8 + x / 2] - 128.0;
                    rgba[pixel * 4 + 0] = color_sample(yy + 1.402 * v);
                    rgba[pixel * 4 + 1] = color_sample(yy - 0.344136 * u - 0.714136 * v);
                    rgba[pixel * 4 + 2] = color_sample(yy + 1.772 * u);
                    if (movie->info.alpha_encoding == 1) {
                        rgba[pixel * 4 + 3] = alpha_blocks[block][at];
                    } else {
                        rgba[pixel * 4 + 3] = deflate_alpha[pixel];
                    }
                }
            }
        }
    }
    return RPKRKR_AMV_OK;
}

RPKRKR_AMV_API const char *rpkrkr_amv_error_text(int error_code) {
    switch (error_code) {
        case RPKRKR_AMV_OK: return "Success";
        case RPKRKR_AMV_EMPTY_PACKET: return "Empty AlphaMovie packet";
        case RPKRKR_AMV_INVALID_SIGNATURE: return "This file is not Alpha Movie File.";
        case RPKRKR_AMV_INVALID_REVISION: return "Invalid File revision number.";
        case RPKRKR_AMV_INVALID_HEADER: return "File format error.";
        case RPKRKR_AMV_INVALID_DIMENSIONS: return "Screen size is zero ?";
        case RPKRKR_AMV_INVALID_FRAME_COUNT: return "Not found frame in this file.";
        case RPKRKR_AMV_INVALID_PACKET: return "File format error.";
        case RPKRKR_AMV_OUT_OF_MEMORY: return "Decode error.";
        case RPKRKR_AMV_INVALID_ARGUMENT: return "Decode error.";
        case RPKRKR_AMV_TRUNCATED_ENTROPY: return "Decode error.";
        case RPKRKR_AMV_INVALID_HUFFMAN: return "Decode error.";
        case RPKRKR_AMV_INVALID_COEFFICIENT: return "Decode error.";
        case RPKRKR_AMV_INVALID_ALPHA: return "Decode error.";
        case RPKRKR_AMV_INVALID_FRAME_RATE: return "Invalid frame rate.";
        case RPKRKR_AMV_FILE_READ_ERROR: return "File read error";
        case RPKRKR_AMV_FRAME_READ_ERROR: return "Read error.";
        case RPKRKR_AMV_INVALID_QUANTIZATION: return "Invalid Quantaization table size.";
        case RPKRKR_AMV_INVALID_ATTRIBUTE: return "Invalid Attribute.";
        default: return "Decode error.";
    }
}
