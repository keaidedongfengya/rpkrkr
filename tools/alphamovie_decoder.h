#ifndef RPKRKR_ALPHAMOVIE_DECODER_H
#define RPKRKR_ALPHAMOVIE_DECODER_H

#include <stddef.h>
#include <stdint.h>

#if defined(_WIN32)
#define RPKRKR_AMV_API __declspec(dllexport)
#else
#define RPKRKR_AMV_API __attribute__((visibility("default")))
#endif

typedef struct rpkrkr_amv_movie rpkrkr_amv_movie;

typedef struct {
    uint32_t frame_count;
    uint32_t fps_scale;
    uint32_t fps_rate;
    uint16_t width;
    uint16_t height;
    uint8_t alpha_encoding;
    uint8_t reserved[3];
    uint32_t packet_count;
} rpkrkr_amv_info;

typedef struct {
    uint32_t sequence;
    int16_t left;
    int16_t top;
    uint16_t width;
    uint16_t height;
    uint64_t alpha_offset;
    uint64_t alpha_size;
    uint64_t entropy_offset;
    uint64_t entropy_size;
} rpkrkr_amv_packet;

enum {
    RPKRKR_AMV_OK = 0,
    RPKRKR_AMV_EMPTY_PACKET = 1,
    RPKRKR_AMV_INVALID_SIGNATURE = 2,
    RPKRKR_AMV_INVALID_REVISION = 3,
    RPKRKR_AMV_INVALID_HEADER = 4,
    RPKRKR_AMV_INVALID_DIMENSIONS = 5,
    RPKRKR_AMV_INVALID_FRAME_COUNT = 6,
    RPKRKR_AMV_INVALID_PACKET = 7,
    RPKRKR_AMV_OUT_OF_MEMORY = 8,
    RPKRKR_AMV_INVALID_ARGUMENT = 9,
    RPKRKR_AMV_TRUNCATED_ENTROPY = 10,
    RPKRKR_AMV_INVALID_HUFFMAN = 11,
    RPKRKR_AMV_INVALID_COEFFICIENT = 12,
    RPKRKR_AMV_INVALID_ALPHA = 13,
    RPKRKR_AMV_INVALID_FRAME_RATE = 14,
    RPKRKR_AMV_FILE_READ_ERROR = 15,
    RPKRKR_AMV_FRAME_READ_ERROR = 16,
    RPKRKR_AMV_INVALID_QUANTIZATION = 17,
    RPKRKR_AMV_INVALID_ATTRIBUTE = 18
};

RPKRKR_AMV_API rpkrkr_amv_movie *rpkrkr_amv_open(
    const uint8_t *data, size_t data_size, int *error_code);
RPKRKR_AMV_API void rpkrkr_amv_close(rpkrkr_amv_movie *movie);
RPKRKR_AMV_API int rpkrkr_amv_get_info(
    const rpkrkr_amv_movie *movie, rpkrkr_amv_info *info);
RPKRKR_AMV_API int rpkrkr_amv_get_packet(
    const rpkrkr_amv_movie *movie, uint32_t index, rpkrkr_amv_packet *packet);
RPKRKR_AMV_API int rpkrkr_amv_decode_packet(
    const rpkrkr_amv_movie *movie, uint32_t index,
    const uint8_t *deflate_alpha, size_t deflate_alpha_size,
    uint8_t *rgba, size_t rgba_size);
RPKRKR_AMV_API const char *rpkrkr_amv_error_text(int error_code);

#endif
