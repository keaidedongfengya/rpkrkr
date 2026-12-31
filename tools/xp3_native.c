/* Optional LZ4 block decoder for ordinary XP3 imports. */
#include <stddef.h>
#include <stdint.h>
#include <string.h>

#if defined(_WIN32)
#define RPK_EXPORT __declspec(dllexport)
#else
#define RPK_EXPORT __attribute__((visibility("default")))
#endif

RPK_EXPORT unsigned rpkrkr_xp3_abi(void) { return 1; }

static int extend_length(const uint8_t *src, size_t size, size_t *pos, size_t *length) {
    uint8_t byte;
    do {
        if (*pos >= size) return 0;
        byte = src[(*pos)++];
        if (*length > SIZE_MAX - byte) return 0;
        *length += byte;
    } while (byte == 255);
    return 1;
}

/* A null destination validates the block and reports its exact output size. */
RPK_EXPORT int rpkrkr_xp3_lz4_block(const uint8_t *src, size_t size, uint8_t *dst,
                                    size_t capacity, size_t *written) {
    size_t pos = 0, out = 0;
    if ((!src && size) || !written) return 0;
    *written = 0;
    while (pos < size) {
        uint8_t token = src[pos++];
        size_t literal = token >> 4;
        if (literal == 15 && !extend_length(src, size, &pos, &literal)) return 0;
        if (literal > size - pos || literal > SIZE_MAX - out) return 0;
        if (dst) {
            if (literal > capacity - out) return 0;
            if (literal) memcpy(dst + out, src + pos, literal);
        }
        pos += literal;
        out += literal;
        if (pos == size) break;

        if (size - pos < 2) return 0;
        size_t offset = src[pos] | ((size_t)src[pos + 1] << 8);
        pos += 2;
        if (!offset || offset > out) return 0;

        size_t match = token & 15;
        if (match == 15 && !extend_length(src, size, &pos, &match)) return 0;
        if (match > SIZE_MAX - 4) return 0;
        match += 4;
        if (match > SIZE_MAX - out) return 0;
        if (dst) {
            if (match > capacity - out) return 0;
            if (offset >= match) {
                memcpy(dst + out, dst + out - offset, match);
            } else if (offset == 1) {
                memset(dst + out, dst[out - 1], match);
            } else {
                /* Seed the match, then double the available bytes per copy. */
                memcpy(dst + out, dst + out - offset, offset);
                for (size_t copied = offset; copied < match;) {
                    size_t n = match - copied < copied ? match - copied : copied;
                    memcpy(dst + out + copied, dst + out, n);
                    copied += n;
                }
            }
        }
        out += match;
    }
    *written = out;
    return 1;
}
