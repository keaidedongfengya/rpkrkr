#include "tjs_native.h"

static uint32_t escaped_character(uint8_t character, uint8_t output[2]) {
    switch (character) {
    case '\a': output[0] = '\\'; output[1] = 'a'; return 2;
    case '\b': output[0] = '\\'; output[1] = 'b'; return 2;
    case '\f': output[0] = '\\'; output[1] = 'f'; return 2;
    case '\n': output[0] = '\\'; output[1] = 'n'; return 2;
    case '\r': output[0] = '\\'; output[1] = 'r'; return 2;
    case '\t': output[0] = '\\'; output[1] = 't'; return 2;
    case '\v': output[0] = '\\'; output[1] = 'v'; return 2;
    case '\\': output[0] = '\\'; output[1] = '\\'; return 2;
    case '\'': output[0] = '\\'; output[1] = '\''; return 2;
    case '"': output[0] = '\\'; output[1] = '"'; return 2;
    default: return 0;
    }
}

static int is_hex_digit(uint8_t character) {
    return (character >= '0' && character <= '9') ||
           (character >= 'a' && character <= 'f') ||
           (character >= 'A' && character <= 'F');
}

RPKRKR_TJS_EXPORT uint32_t rpkrkr_tjs_escape_c(
    const uint8_t *source, uint32_t source_length,
    uint8_t *output, uint32_t output_capacity) {
    if ((!source && source_length) || (!output && output_capacity)) {
        return UINT32_MAX;
    }

    uint32_t written = 0;
    int after_hex_escape = 0;
    for (uint32_t index = 0; index < source_length && source[index]; index++) {
        uint8_t character = source[index];
        uint8_t pair[2];
        uint32_t escaped_length = escaped_character(character, pair);
        if (escaped_length) {
            if (output_capacity - written < escaped_length) {
                return UINT32_MAX;
            }
            output[written++] = pair[0];
            output[written++] = pair[1];
            after_hex_escape = 0;
        } else if (character < 0x20 || (after_hex_escape && is_hex_digit(character))) {
            if (output_capacity - written < 4) {
                return UINT32_MAX;
            }
            static const uint8_t digits[] = "0123456789abcdef";
            output[written++] = '\\';
            output[written++] = 'x';
            output[written++] = digits[character >> 4];
            output[written++] = digits[character & 0x0f];
            after_hex_escape = 1;
        } else {
            if (written == output_capacity) {
                return UINT32_MAX;
            }
            output[written++] = character;
            after_hex_escape = 0;
        }
    }
    return written;
}

uint32_t rpkrkr_tjs_abi(void)
{
    return 1;
}
