#include "tjs_vm.h"

#include <math.h>
#include <stddef.h>
#include <string.h>

enum {
    HOST, NOP, CP, CL, TT, TF, CEQ, CDEQ, CLT, CGT, SETF, SETNF, LNOT, NF,
    JF, JNF, JMP, INC, DEC, LOR, LAND, BOR, BXOR, BAND, SAR, SAL, SR,
    ADD, SUB, MOD, DIV, IDIV, MUL, BNOT, NUM, CHS, INT, REAL, CHKINV, RET
};

enum { ABSENT, VOID, INTEGER, BOOLEAN, FLOAT, OPAQUE };
enum { AT_HOST = 1, RETURNED, AT_LIMIT, FELL_OFF };
enum { HEADER_BYTES = 32, VALIDATE_HEADER = 16, RECORD_BYTES = 16, PACKET_LIMIT = 4 * 1024 * 1024 };
#define MAGIC UINT32_C(0x314d5654)
#define VALIDATE_MAGIC UINT32_C(0x32545654)
#define CHANGED UINT32_C(0x80000000)

_Static_assert(sizeof(double) == sizeof(uint64_t), "VM1 requires 64-bit double slots");

typedef struct {
    uint64_t bits;
    uint32_t type;
    uint32_t origin;
    uint32_t inserted;
} slot;

static uint32_t read16(const uint8_t *p) {
    return (uint32_t)p[0] | (uint32_t)p[1] << 8;
}

static uint32_t read32(const uint8_t *p) {
    return (uint32_t)p[0] | (uint32_t)p[1] << 8 | (uint32_t)p[2] << 16 | (uint32_t)p[3] << 24;
}

static void write32(uint8_t *p, uint32_t value) {
    p[0] = (uint8_t)value;
    p[1] = (uint8_t)(value >> 8);
    p[2] = (uint8_t)(value >> 16);
    p[3] = (uint8_t)(value >> 24);
}

static slot read_slot(const uint8_t *p) {
    slot value;
    value.bits = (uint64_t)read32(p) | (uint64_t)read32(p + 4) << 32;
    uint32_t metadata = read32(p + 8);
    value.type = metadata & 255;
    value.origin = read32(p + 12);
    value.inserted = (metadata & ~CHANGED) >> 8;
    return value;
}

static void write_slot(uint8_t *p, slot value) {
    write32(p, (uint32_t)value.bits);
    write32(p + 4, (uint32_t)(value.bits >> 32));
    write32(p + 8, value.type | CHANGED | (value.inserted << 8));
    write32(p + 12, value.origin);
}

static int64_t as_signed(uint64_t bits) {
    if (bits <= INT64_MAX) {
        return (int64_t)bits;
    }
    return -1 - (int64_t)(UINT64_MAX - bits);
}

static double as_float(slot value) {
    if (value.type == FLOAT) {
        double real;
        memcpy(&real, &value.bits, sizeof(real));
        return real;
    }
    return (double)as_signed(value.bits);
}

static slot from_float(double real, uint32_t origin) {
    slot value = {0, FLOAT, origin, 0};
    memcpy(&value.bits, &real, sizeof(real));
    return value;
}

/* Conversion can produce a Python integer outside a signed 64-bit slot. */
static int as_integer(slot value, uint64_t *bits) {
    *bits = value.bits;
    if (value.type == FLOAT) {
        double real = as_float(value);
        if (!isfinite(real)) {
            *bits = 0;
        } else if (real >= -0x1p63 && real < 0x1p63) {
            *bits = (uint64_t)(int64_t)real;
        } else {
            return 0;
        }
    }
    return 1;
}

static int truth(slot value) {
    return value.type == FLOAT ? as_float(value) != 0.0 : value.bits != 0;
}

static int exact_double(slot value) {
    return value.type == FLOAT || (as_signed(value.bits) >= -INT64_C(9007199254740992)
                                  && as_signed(value.bits) <= INT64_C(9007199254740992));
}

static int compare(uint32_t op, slot a, slot b, uint32_t *flag) {
    if (op == CDEQ) {
        if (a.type == ABSENT) a.type = VOID;
        if (b.type == ABSENT) b.type = VOID;
        if (a.type != b.type && !((a.type == BOOLEAN || a.type == INTEGER)
                                && (b.type == BOOLEAN || b.type == INTEGER))) {
            *flag = 0;
            return 1;
        }
    }
    if (a.type == FLOAT || b.type == FLOAT) {
        if (!exact_double(a) || !exact_double(b)) {
            return 0;
        }
        double x = as_float(a), y = as_float(b);
        *flag = op == CLT ? x < y : op == CGT ? x > y : x == y;
    } else {
        int64_t x = as_signed(a.bits), y = as_signed(b.bits);
        *flag = op == CLT ? x < y : op == CGT ? x > y : x == y;
    }
    return 1;
}

static int arithmetic(uint32_t op, slot a, slot b, slot *out) {
    if (op == LOR || op == LAND) {
        out->bits = op == LOR ? truth(a) || truth(b) : truth(a) && truth(b);
        return 1;
    }
    if ((op == ADD || op == SUB || op == MUL || op == INC || op == DEC || op == DIV)
            && (a.type == FLOAT || b.type == FLOAT || op == DIV)) {
        if (op == DIV && a.type != FLOAT && b.type != FLOAT
                && (!exact_double(a) || !exact_double(b))) {
            return 0;
        }
        double x = as_float(a), y = as_float(b), result;
        switch (op) {
            case ADD: result = x + y; break;
            case SUB: result = x - y; break;
            case MUL: result = x * y; break;
            case INC: result = x + 1.0; break;
            case DEC: result = x - 1.0; break;
            default:
                /* Python handles zero division and the non-finite cases. */
                if (y == 0.0) return 0;
                result = x / y;
                break;
        }
        if (!isfinite(x) || !isfinite(y) || !isfinite(result)) return 0;
        *out = from_float(result, out->origin);
        return 1;
    }
    uint64_t x, y;
    if (!as_integer(a, &x) || !as_integer(b, &y)) return 0;
    unsigned count = (unsigned)(y & 63);
    switch (op) {
        case INC:
            if (x == INT64_MAX) return 0;
            out->bits = x + 1;
            break;
        case DEC:
            if (x == (UINT64_C(1) << 63)) return 0;
            out->bits = x - 1;
            break;
        case ADD: out->bits = x + y; break;
        case SUB: out->bits = x - y; break;
        case MUL: out->bits = x * y; break;
        case BOR: out->bits = x | y; break;
        case BXOR: out->bits = x ^ y; break;
        case BAND: out->bits = x & y; break;
        case SAL: out->bits = x << count; break;
        case SR: out->bits = x >> count; break;
        case SAR:
            out->bits = x >> count;
            if (count && (x >> 63)) out->bits |= UINT64_MAX << (64 - count);
            break;
        case MOD:
        case IDIV:
            if (y == 0) return 0;
            if (x == (UINT64_C(1) << 63) && y == UINT64_MAX) {
                out->bits = op == MOD ? 0 : x;
            } else {
                out->bits = (uint64_t)(op == MOD ? as_signed(x) % as_signed(y)
                                                : as_signed(x) / as_signed(y));
            }
            break;
        default: return 0;
    }
    return 1;
}

static int convert(uint32_t op, slot input, slot *out) {
    switch (op) {
        case LNOT: out->bits = !truth(input); break;
        case BNOT:
            if (!as_integer(input, &out->bits)) return 0;
            out->bits = ~out->bits;
            break;
        case NUM:
            if (input.type == FLOAT || input.type == INTEGER) *out = input;
            else out->bits = input.bits;
            break;
        case CHS:
            if (input.type == FLOAT) {
                *out = from_float(-as_float(input), out->origin);
            } else {
                if (input.bits == (UINT64_C(1) << 63)) return 0;
                out->bits = 0 - input.bits;
            }
            break;
        case INT:
            if (input.type == INTEGER) *out = input;
            else if (!as_integer(input, &out->bits)) return 0;
            break;
        case REAL:
            if (input.type == FLOAT) *out = input;
            else *out = from_float(as_float(input), out->origin);
            break;
        case CHKINV: out->bits = 1; break;
        default: return 0;
    }
    return 1;
}

/* TVT2 validates instruction widths and relative jump targets in raw TJS2100 words.
   The Python loader supplies the opcode table and owns the original diagnostic path. */
static uint32_t validate_words(uint8_t *packet, uint32_t bytes) {
    enum { WIDTH_JUMP = 128, CALL = 126, CALL_MEMBER = 127, START = 1, TARGET = 2 };
    if (bytes < VALIDATE_HEADER) return 0;
    uint32_t words = read32(packet + 4), kinds = read32(packet + 8);
    if (words == 0 || kinds == 0 || kinds > INT16_MAX
            || VALIDATE_HEADER + kinds + 3 * (uint64_t)words != bytes) {
        return 0;
    }
    const uint8_t *widths = packet + VALIDATE_HEADER;
    const uint8_t *code = widths + kinds;
    uint8_t *marks = packet + VALIDATE_HEADER + kinds + 2 * words;
    memset(marks, 0, words);
    uint32_t pc = 0, count = 0;
    while (pc < words) {
        const uint8_t *instruction = code + 2 * pc;
        uint32_t op = read16(instruction);
        if (op >= kinds) return 0;
        uint32_t width = widths[op];
        if (width == CALL || width == CALL_MEMBER) {
            uint32_t fixed = width == CALL ? 3 : 4;
            if (pc + fixed >= words) return 0;
            uint32_t argc = read16(instruction + 2 * fixed);
            width = fixed + 1;
            if (argc < 32768) width += argc;
            else if (argc == 65534) {
                if (pc + width >= words) return 0;
                uint32_t spread = read16(instruction + 2 * width);
                if (spread >= 32768) return 0;
                width += 1 + 2 * spread;
            } else if (argc != 65535) return 0;
        } else if (width & WIDTH_JUMP) {
            width &= ~WIDTH_JUMP;
            if (width < 2 || pc + 1 >= words) return 0;
            uint32_t delta = read16(instruction + 2);
            uint32_t target = pc + delta - (delta >= 32768 ? 65536 : 0);
            if (target >= words) return 0;
            marks[target] |= TARGET;
        }
        if (!width || width > words - pc) return 0;
        marks[pc] |= START;
        ++count;
        pc += width;
    }
    for (uint32_t i = 0; i < words; ++i) {
        if (marks[i] == TARGET) return 0;
    }
    write32(packet + 12, count);
    return 1;
}

uint32_t rpkrkr_tjs_vm_packet(uint8_t *packet, uint32_t bytes) {
    /* Header words are magic, instruction count, slot count, next pc, flag,
       budget, completed steps, and stop reason. The Python caller owns copies
       of all slots and commits the response only after this routine succeeds. */
    if (packet == NULL || bytes < VALIDATE_HEADER || bytes > PACKET_LIMIT) return 0;
    uint32_t magic = read32(packet);
    if (magic == VALIDATE_MAGIC) return validate_words(packet, bytes);
    if (bytes < HEADER_BYTES || magic != MAGIC) return 0;
    uint32_t instructions = read32(packet + 4), slots = read32(packet + 8);
    uint32_t pc = read32(packet + 12), flag = read32(packet + 16), budget = read32(packet + 20);
    if (slots == 0 || pc > instructions || flag > 1 || budget > 1000000
            || HEADER_BYTES + RECORD_BYTES * ((uint64_t)instructions + slots) != bytes) {
        return 0;
    }

    const uint8_t *code = packet + HEADER_BYTES;
    uint8_t *values = packet + HEADER_BYTES + RECORD_BYTES * instructions;
    uint32_t steps = 0, status = AT_HOST;
    while (pc < instructions && steps < budget) {
        const uint8_t *instruction = code + RECORD_BYTES * pc;
        uint32_t op = read32(instruction), a = read32(instruction + 4), b = read32(instruction + 8);
        uint32_t next = pc + 1;
        if (op == HOST) break;
        if (op == RET) {
            ++steps;
            pc = next;
            status = RETURNED;
            break;
        }
        if (op == JMP || op == JF || op == JNF) {
            if (a >= instructions) return 0;
            if (op == JMP || flag == (op == JF)) next = a;
        } else if (op == NF) {
            flag = !flag;
        } else if (op != NOP) {
            if (a >= slots || b >= slots || op > RET) return 0;
            uint8_t *target = values + RECORD_BYTES * a;
            slot left = read_slot(target), right = read_slot(values + RECORD_BYTES * b);
            slot result = {0, INTEGER, slots + steps, 0};
            if (left.type >= OPAQUE) break;
            if (op >= TT && op <= CGT) {
                if (op == TT || op == TF) flag = truth(left) == (op == TT);
                else if (right.type >= OPAQUE || !compare(op, left, right, &flag)) break;
            } else {
                if (op == CP) {
                    if (right.type >= OPAQUE) break;
                    result = right;
                    if (result.type == ABSENT) result.type = VOID;
                } else if (op == CL) {
                    result.type = ABSENT;
                } else if (op == SETF || op == SETNF) {
                    result.bits = flag == (op == SETF);
                } else if (op >= INC && op <= MUL) {
                    if (right.type >= OPAQUE || !arithmetic(op, left, right, &result)) break;
                } else if (!convert(op, left, &result)) {
                    break;
                }
                result.inserted = result.type == ABSENT ? 0 : left.type == ABSENT ? steps + 1 : left.inserted;
                write_slot(target, result);
            }
        }
        pc = next;
        ++steps;
    }
    if (status != RETURNED) {
        if (pc == instructions) status = FELL_OFF;
        else if (steps == budget) status = AT_LIMIT;
    }
    write32(packet + 12, pc);
    write32(packet + 16, flag);
    write32(packet + 24, steps);
    write32(packet + 28, status);
    return 1;
}
