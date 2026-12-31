#include "tjs_native.h"
#include <stddef.h>

/* Little-endian packet: 10 header words, variant cells, then instructions.
 * Python commits the variable and register cells only after a successful HALT.
 */
enum {
    MAGIC = 0x33455654u,
    HEADER_WORDS = 10,
    VALUE_WORDS = 5,
    INSTRUCTION_WORDS = 4,
    MAX_PACKET = 1024 * 1024,
    MAX_CELLS = 256,
    MAX_STEPS = 2000000,
    MAX_ITERATIONS = 10000000,

    INTEGER = 1,
    BOOLEAN = 2,
    WRITTEN = 4,
    REAL = 8,

    HALT = 0,
    PUSH,
    LOAD,
    WRITE_VAR,
    WRITE_REG,
    POP,
    META,
    JUMP,
    BRANCH,
    RESET,
    GUARD,
    BINARY,
    UNARY,
    INCREMENT,
    SWAP,

    ADD = 0,
    SUB,
    MUL,
    QUOTIENT,
    REMAINDER,
    AND,
    OR,
    XOR,
    SHL,
    SAR,
    SHR,
    EQ,
    NE,
    LT,
    GT,
    LE,
    GE,
    STRICT_EQ,
    STRICT_NE,
    DIVIDE,

    NEG = 0,
    POS,
    BITNOT,
    NOT,
};

typedef struct {
    uint64_t bits;
    uint32_t kind;
    uint32_t origin;
} Value;

static uint32_t finite_bits(uint64_t bits) {
    return (bits & UINT64_C(0x7ff0000000000000)) != UINT64_C(0x7ff0000000000000);
}

static uint32_t valid(Value value) {
    switch (value.kind) {
        case INTEGER: return 1;
        case BOOLEAN: return value.bits <= 1;
        case REAL: return finite_bits(value.bits);
        default: return 0;
    }
}

static uint32_t truth(Value value) {
    return (value.kind == REAL ? value.bits << 1 : value.bits) != 0;
}

static double real_value(uint64_t bits) {
    union { uint64_t bits; double number; } value = {.bits = bits};
    return value.number;
}

static uint64_t real_bits(double number) {
    union { uint64_t bits; double number; } value = {.number = number};
    return value.bits;
}

static uint32_t exact_real(Value value, double *number) {
    if (value.kind == REAL) {
        *number = real_value(value.bits);
        return 1;
    }
    const uint64_t exact = UINT64_C(1) << 53;
    if (value.bits > exact && value.bits < -exact) {
        return 0;
    }
    *number = value.bits >> 63 ? -(double)(-value.bits) : (double)value.bits;
    return 1;
}

static uint32_t get_word(const uint8_t *words, uint32_t index) {
    const uint8_t *word = words + (size_t)index * 4;
    return (uint32_t)word[0] | (uint32_t)word[1] << 8 |
           (uint32_t)word[2] << 16 | (uint32_t)word[3] << 24;
}

static void set_word(uint8_t *words, uint32_t index, uint32_t value) {
    uint8_t *word = words + (size_t)index * 4;
    word[0] = (uint8_t)value;
    word[1] = (uint8_t)(value >> 8);
    word[2] = (uint8_t)(value >> 16);
    word[3] = (uint8_t)(value >> 24);
}

static uint64_t get_bits(const uint8_t *words, uint32_t index) {
    return (uint64_t)get_word(words, index) | (uint64_t)get_word(words, index + 1) << 32;
}

static Value read_value(const uint8_t *cells, uint32_t index) {
    const uint8_t *cell = cells + (size_t)index * VALUE_WORDS * 4;
    return (Value){get_bits(cell, 0), get_word(cell, 2), get_word(cell, 3)};
}

static void write_value(uint8_t *cells, uint32_t index, Value value, uint32_t step) {
    uint8_t *cell = cells + (size_t)index * VALUE_WORDS * 4;
    if (!(get_word(cell, 2) & WRITTEN)) {
        set_word(cell, 4, step);
    }
    set_word(cell, 0, (uint32_t)value.bits);
    set_word(cell, 1, (uint32_t)(value.bits >> 32));
    set_word(cell, 2, value.kind | WRITTEN);
    set_word(cell, 3, value.origin);
}

static uint32_t real_binary(Value *left, Value right, uint32_t op, uint32_t origin) {
    double x, y, number;
    uint64_t result;

    if ((op == STRICT_EQ || op == STRICT_NE) && (left->kind == REAL) != (right.kind == REAL)) {
        *left = (Value){op == STRICT_NE, BOOLEAN, origin};
        return 1;
    }
    if (!exact_real(*left, &x) || !exact_real(right, &y)) {
        return 0;
    }
    switch (op) {
        case ADD: number = x + y; break;
        case SUB: number = x - y; break;
        case MUL: number = x * y; break;
        case DIVIDE:
            if (y == 0.0) {
                return 0;
            }
            number = x / y;
            break;
        case STRICT_EQ:
        case EQ: result = x == y; goto comparison;
        case STRICT_NE:
        case NE: result = x != y; goto comparison;
        case LT: result = x < y; goto comparison;
        case GT: result = x > y; goto comparison;
        case LE: result = x <= y; goto comparison;
        case GE: result = x >= y; goto comparison;
        default: return 0;
    }
    result = real_bits(number);
    if (!finite_bits(result)) {
        return 0;
    }
    *left = (Value){result, REAL, origin};
    return 1;

comparison:
    *left = (Value){result, BOOLEAN, origin};
    return 1;
}

static uint32_t binary(Value *left, Value right, uint32_t op, uint32_t origin) {
    if (left->kind == REAL || right.kind == REAL || op == DIVIDE) {
        return real_binary(left, right, op, origin);
    }
    const uint64_t sign = UINT64_C(1) << 63;
    uint64_t x = left->bits, y = right.bits;
    uint32_t shift = (uint32_t)(y & 63u);
    uint32_t kind = op >= EQ ? BOOLEAN : INTEGER;
    uint64_t result;

    switch (op) {
        case ADD: result = x + y; break;
        case SUB: result = x - y; break;
        case MUL: result = x * y; break;
        case QUOTIENT:
        case REMAINDER: {
            uint64_t numerator = x & sign ? -x : x;
            uint64_t denominator = y & sign ? -y : y;
            if (!denominator) {
                return 0;
            }
            if (op == QUOTIENT) {
                result = numerator / denominator;
                if ((x ^ y) & sign) {
                    result = -result;
                }
            } else {
                result = numerator % denominator;
                if (x & sign) {
                    result = -result;
                }
            }
            break;
        }
        case AND: result = x & y; break;
        case OR: result = x | y; break;
        case XOR: result = x ^ y; break;
        case SHL: result = x << shift; break;
        case SAR:
            result = x >> shift;
            if ((x & sign) && shift) {
                result |= UINT64_MAX << (64 - shift);
            }
            break;
        case SHR: result = x >> shift; break;
        case STRICT_EQ:
        case EQ: result = x == y; break;
        case STRICT_NE:
        case NE: result = x != y; break;
        case LT: result = (x ^ sign) < (y ^ sign); break;
        case GT: result = (x ^ sign) > (y ^ sign); break;
        case LE: result = (x ^ sign) <= (y ^ sign); break;
        case GE: result = (x ^ sign) >= (y ^ sign); break;
        default: return 0;
    }
    *left = (Value){result, kind, origin};
    return 1;
}

static uint32_t unary(Value *value, uint32_t op, uint32_t origin) {
    uint64_t bits = value->bits;
    if (value->kind == REAL) {
        switch (op) {
            case NEG:
                *value = (Value){bits ^ (UINT64_C(1) << 63), REAL, origin};
                return 1;
            case POS: return 1;
            case NOT:
                *value = (Value){!truth(*value), INTEGER, origin};
                return 1;
            default: return 0;
        }
    }
    switch (op) {
        case NEG:
            if (bits == (UINT64_C(1) << 63)) {
                return 0;
            }
            bits = -bits;
            break;
        case POS:
            if (value->kind == INTEGER) {
                return 1;
            }
            break;
        case BITNOT: bits = ~bits; break;
        case NOT: bits = !bits; break;
        default: return 0;
    }
    *value = (Value){bits, INTEGER, origin};
    return 1;
}

RPKRKR_TJS_EXPORT uint32_t rpkrkr_tjs_eval_run(uint8_t *packet, uint32_t size) {
    Value stack[MAX_CELLS];
    uint32_t counters[MAX_CELLS] = {0};
    uint32_t count, variables, registers, loops;
    uint32_t pc = 0, top = 0, next = 0, result = 0;
    uint32_t meta = 0;
    uint8_t *cells;
    const uint8_t *code;

    if (!packet || size < HEADER_WORDS * 4 || size > MAX_PACKET || size % 4 ||
        get_word(packet, 0) != MAGIC) {
        return 0;
    }
    count = get_word(packet, 1);
    variables = get_word(packet, 2);
    registers = get_word(packet, 3);
    loops = get_word(packet, 4);
    if (!count || variables > MAX_CELLS || registers > MAX_CELLS || loops > MAX_CELLS ||
        count > MAX_PACKET / (INSTRUCTION_WORDS * 4) ||
        size != 4 * (HEADER_WORDS + VALUE_WORDS * (variables + registers) + INSTRUCTION_WORDS * count) ||
        get_word(packet, 5) || get_word(packet, 6) || get_word(packet, 7) ||
        get_word(packet, 8) || get_word(packet, 9)) {
        return 0;
    }
    cells = packet + HEADER_WORDS * 4;
    code = cells + (size_t)(variables + registers) * VALUE_WORDS * 4;

    for (uint32_t steps = 1; pc < count && steps <= MAX_STEPS; ++steps) {
        const uint8_t *instruction = code + (size_t)pc * INSTRUCTION_WORDS * 4;
        uint32_t op = get_word(instruction, 0), arg = get_word(instruction, 1);
        uint32_t flags = get_word(instruction, 2), origin = variables + steps;
        Value value;
        ++pc;
        switch (op) {
            case HALT:
                if (top) {
                    return 0;
                }
                set_word(packet, 5, 1);
                set_word(packet, 6, next);
                set_word(packet, 7, result);
                set_word(packet, 8, steps);
                set_word(packet, 9, meta);
                return 1;
            case PUSH:
                value = (Value){get_bits(instruction, 2), arg, origin};
                if (top == MAX_CELLS || !valid(value)) {
                    return 0;
                }
                stack[top++] = value;
                break;
            case LOAD:
                if (top == MAX_CELLS || arg >= variables) {
                    return 0;
                }
                value = read_value(cells, arg);
                value.kind &= ~WRITTEN;
                if (!valid(value)) {
                    return 0;
                }
                stack[top++] = value;
                break;
            case WRITE_VAR:
            case WRITE_REG:
                if (!top || arg >= (op == WRITE_VAR ? variables : registers)) {
                    return 0;
                }
                write_value(cells, arg + (op == WRITE_REG ? variables : 0), stack[top - 1], steps);
                break;
            case POP:
                if (!top) {
                    return 0;
                }
                --top;
                break;
            case META:
                if (arg > registers || flags > registers) {
                    return 0;
                }
                next = arg;
                result = flags;
                meta = 1;
                break;
            case JUMP: pc = arg; break;
            case BRANCH:
                if (!top) {
                    return 0;
                }
                if (!truth(stack[--top])) {
                    pc = arg;
                }
                break;
            case RESET:
            case GUARD:
                if (arg >= loops) {
                    return 0;
                }
                if (op == RESET) {
                    counters[arg] = 0;
                } else if (++counters[arg] > MAX_ITERATIONS) {
                    return 0;
                }
                break;
            case BINARY:
                if (top < 2 || !binary(&stack[top - 2], stack[top - 1], arg, origin)) {
                    return 0;
                }
                --top;
                break;
            case UNARY:
                if (!top || !unary(&stack[top - 1], arg, origin)) {
                    return 0;
                }
                break;
            case INCREMENT:
                if (top == MAX_CELLS || arg >= variables || flags > 3) {
                    return 0;
                }
                value = read_value(cells, arg);
                value.kind &= ~WRITTEN;
                if (!valid(value)) {
                    return 0;
                }
                stack[top] = value;
                if (value.kind == REAL) {
                    double delta = (flags & 1) ? -1.0 : 1.0;
                    value = (Value){real_bits(real_value(value.bits) + delta), REAL, origin};
                } else {
                    if ((flags & 1) ? value.bits == (UINT64_C(1) << 63)
                                    : value.bits == INT64_MAX) {
                        return 0;
                    }
                    value = (Value){(flags & 1) ? value.bits - 1 : value.bits + 1, INTEGER, origin};
                }
                write_value(cells, arg, value, steps);
                if (!(flags & 2)) {
                    stack[top] = value;
                }
                ++top;
                break;
            case SWAP:
                if (top < 2) {
                    return 0;
                }
                value = stack[top - 2];
                stack[top - 2] = stack[top - 1];
                stack[top - 1] = value;
                break;
            default: return 0;
        }
    }
    return 0;
}
