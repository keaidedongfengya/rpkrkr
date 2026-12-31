#include "tjs_native.h"
#include <stddef.h>

enum { IDENTIFIER = 1, OPERATOR = 2, DECIMAL = 3, OCTAL = 4,
       REAL = 5, HEXADECIMAL = 6, BINARY = 7, PLAIN_STRING = 8 };

typedef struct {
    uint32_t pos;
    uint32_t line;
    uint32_t col;
} Cursor;

typedef struct {
    uint32_t kind;
    uint32_t start;
    uint32_t end;
    uint32_t line;
    uint32_t col;
} Span;

_Static_assert(sizeof(Cursor) == 12, "TJS source cursor ABI size");
_Static_assert(sizeof(Span) == 20, "TJS source span ABI size");

static uint32_t codepoint(const uint8_t *source, uint32_t pos, uint32_t width) {
    const uint8_t *unit = source + (size_t)pos * width;
    if (width == 1) {
        return unit[0];
    }
    return (uint32_t)unit[0] | (uint32_t)unit[1] << 8 |
           (uint32_t)unit[2] << 16 | (uint32_t)unit[3] << 24;
}

static void advance(Cursor *cursor, uint32_t ch) {
    cursor->pos++;
    if (ch == '\n') {
        cursor->line++;
        cursor->col = 1;
    } else {
        cursor->col++;
    }
}

static int block_comment(const uint8_t *source, uint32_t length, uint32_t width,
                         Cursor *cursor) {
    Cursor scan = *cursor;
    uint32_t level = 1;
    scan.pos += 2;
    scan.col += 2;
    while (scan.pos < length) {
        uint32_t ch = codepoint(source, scan.pos, width);
        uint32_t next = scan.pos + 1 < length ? codepoint(source, scan.pos + 1, width) : 0;
        if (ch == '/' && next == '*') {
            level++;
            scan.pos += 2;
            scan.col += 2;
        } else if (ch == '*' && next == '/') {
            level--;
            scan.pos += 2;
            scan.col += 2;
            if (!level) {
                *cursor = scan;
                return 1;
            }
        } else {
            advance(&scan, ch);
        }
    }
    return 0;
}

static uint32_t operator_length(const uint8_t *source, uint32_t length, uint32_t width,
                                uint32_t start, const uint8_t *options, uint32_t option_count) {
    for (uint32_t i = 0; i < option_count && options[0]; i++, options += 4) {
        uint32_t count = 1;
        while (count < 4 && options[count] && count < length - start &&
               options[count] == codepoint(source, start + count, width)) {
            count++;
        }
        if (count == 4 || !options[count]) {
            return count;
        }
    }
    return 0;
}

static uint32_t peek(const uint8_t *source, uint32_t length, uint32_t width, uint32_t pos) {
    return pos < length ? codepoint(source, pos, width) : 0;
}

static int digit(uint32_t ch) {
    return ch >= '0' && ch <= '9';
}

static int hex_digit(uint32_t ch) {
    return digit(ch) || (ch >= 'a' && ch <= 'f') || (ch >= 'A' && ch <= 'F');
}

/* Locate ordinary literals. Python still converts text to the exact value.
 * Decline malformed, unusually long, and hexadecimal floating literals. */
static uint32_t numeric_span(const uint8_t *source, uint32_t length, uint32_t width,
                             uint32_t start, uint32_t *stop) {
    const uint32_t limit = length - start > 128 ? start + 128 : length;
    const uint32_t initial = codepoint(source, start, width);
    const uint32_t prefix = peek(source, length, width, start + 1);
    uint32_t pos = start, kind = DECIMAL;
    if (initial == '0' && (prefix == 'x' || prefix == 'X' || prefix == 'b' || prefix == 'B')) {
        int hex = prefix == 'x' || prefix == 'X';
        pos += 2;
        uint32_t ch = peek(source, length, width, pos);
        while (pos < limit && (hex ? hex_digit(ch) : (ch == '0' || ch == '1'))) {
            pos++;
            ch = peek(source, length, width, pos);
        }
        if (pos == start + 2 || (pos >= limit && limit != length) || (hex && (ch == '.' || ch == 'p' || ch == 'P')))
            return 0;
        kind = hex ? HEXADECIMAL : BINARY;
    } else {
        int octal = initial == '0';
        uint32_t ch = initial;
        while (pos < limit && digit(ch)) {
            octal &= ch <= '7';
            ch = peek(source, length, width, ++pos);
        }
        if (ch == '.') {
            kind = REAL;
            ch = peek(source, length, width, ++pos);
            while (pos < limit && digit(ch))
                ch = peek(source, length, width, ++pos);
        }
        if (ch == 'e' || ch == 'E') {
            kind = REAL;
            ch = peek(source, length, width, ++pos);
            if (ch == '+' || ch == '-')
                ch = peek(source, length, width, ++pos);
            if (!digit(ch))
                return 0;
            while (pos < limit && digit(ch))
                ch = peek(source, length, width, ++pos);
        }
        if (pos >= limit && limit != length)
            return 0;
        if (kind == DECIMAL && octal && pos - start > 1)
            kind = OCTAL;
    }
    *stop = pos;
    return kind;
}

/* The Python lexer consumes same-line whitespace after the closing quote.
 * Fall back for escapes, newlines, and adjacent same-quote literals. */
static uint32_t plain_string_end(const uint8_t *source, uint32_t length, uint32_t width,
                                 uint32_t start, uint32_t quote) {
    uint32_t pos = start + 1;
    while (pos < length) {
        uint32_t ch = codepoint(source, pos++, width);
        if (ch == '\\' || ch == '\n')
            return 0;
        if (ch != quote)
            continue;
        while (pos < length) {
            ch = codepoint(source, pos, width);
            if (ch == '\n' || ch == quote)
                return 0;
            if (ch != ' ' && (ch < '\t' || ch > '\r'))
                break;
            pos++;
        }
        return pos;
    }
    return 0;
}

/* The source and cursor use code point offsets. Spans report the end column
 * used by the Python lexer. A short batch leaves its first unsupported input
 * at cursor->pos for Python to consume with the rest of the lexical state. */
static uint32_t scan_source(
    const uint8_t *source, uint32_t length, uint32_t width, Cursor *cursor,
    const uint8_t *identifier, const uint8_t *operators, uint32_t operator_stride,
    Span *spans, uint32_t capacity, int literals) {
    uint32_t count = 0;
    while (cursor->pos < length && count < capacity) {
        uint32_t start = cursor->pos;
        uint32_t ch = codepoint(source, start, width);
        if (ch == ' ' || (ch >= '\t' && ch <= '\r')) {
            advance(cursor, ch);
            continue;
        }
        if (ch == '/') {
            if (start + 1 < length) {
                uint32_t next = codepoint(source, start + 1, width);
                if (next == '/') {
                    uint32_t stop = start + 2;
                    while (stop < length && codepoint(source, stop, width) != '\n') {
                        stop++;
                    }
                    cursor->col += stop - start;
                    cursor->pos = stop;
                    continue;
                }
                if (next == '*' && block_comment(source, length, width, cursor)) {
                    continue;
                }
            }
            break;
        }

        uint32_t kind;
        uint32_t end;
        if (literals && digit(ch)) {
            kind = numeric_span(source, length, width, start, &end);
            if (!kind)
                break;
        } else if (literals && (ch == '\'' || ch == '"')) {
            kind = PLAIN_STRING;
            end = plain_string_end(source, length, width, start, ch);
            if (!end)
                break;
        } else if (ch > 255 || (identifier[ch] & 1)) {
            kind = IDENTIFIER;
            end = start + 1;
            while (end < length) {
                ch = codepoint(source, end, width);
                if (ch <= 255 && !(identifier[ch] & 2)) {
                    break;
                }
                end++;
            }
        } else {
            if (ch >= 128 || (ch == '<' && start + 1 < length &&
                              codepoint(source, start + 1, width) == '%')) {
                break;
            }
            uint32_t size = operator_length(source, length, width, start,
                                            operators + (size_t)ch * operator_stride,
                                            operator_stride / 4);
            if (!size) {
                break;
            }
            kind = OPERATOR;
            end = start + size;
        }
        cursor->pos = end;
        cursor->col += end - start;
        spans[count++] = (Span){kind, start, end, cursor->line, cursor->col};
    }
    return count;
}

RPKRKR_TJS_EXPORT uint32_t rpkrkr_tjs_scan_common(
    const uint8_t *source, uint32_t length, uint32_t width, Cursor *cursor,
    const uint8_t *identifier, const uint8_t *operators, uint32_t operator_stride,
    Span *spans, uint32_t capacity) {
    return scan_source(source, length, width, cursor, identifier, operators, operator_stride, spans, capacity, 0);
}

RPKRKR_TJS_EXPORT uint32_t rpkrkr_tjs_scan_literals_v2(
    const uint8_t *source, uint32_t length, uint32_t width, Cursor *cursor,
    const uint8_t *identifier, const uint8_t *operators, uint32_t operator_stride,
    Span *spans, uint32_t capacity) {
    return scan_source(source, length, width, cursor, identifier, operators, operator_stride, spans, capacity, 1);
}
