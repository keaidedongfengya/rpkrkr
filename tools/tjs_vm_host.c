/* Run bytecode slices against the live CPython register dictionary. The
 * translated stream is immutable, and values never leave CPython's heap. */
#include <stddef.h>
#include <stdatomic.h>
#include "tjs_native.h"

typedef struct Object Object;
typedef struct {
    const char *name;
    Object *(*function)(Object *, Object *);
    int flags;
    const char *doc;
} MethodDef;

typedef struct {
    Object *(*tuple_get)(Object *, intptr_t);
    intptr_t (*tuple_size)(Object *);
    Object *(*type)(Object *);
    int (*bytes_view)(Object *, char **, intptr_t *);
    intptr_t (*buffer_size)(Object *);
    char *(*buffer_data)(Object *);
    Object *(*list_get)(Object *, intptr_t);
    Object *(*dict_get)(Object *, Object *);
    int (*dict_set)(Object *, Object *, Object *);
    int (*dict_del)(Object *, Object *);
    int (*dict_next)(Object *, intptr_t *, Object **, Object **);
    long (*as_long)(Object *);
    long long (*as_int64)(Object *, int *);
    Object *(*from_int64)(long long);
    int (*truth)(Object *);
    Object *(*compare)(Object *, Object *, int);
    Object *(*add)(Object *, Object *);
    Object *(*error)(void);
    void (*clear_error)(void);
    void (*set_error)(Object *, const char *);
    void (*inc)(Object *);
    void (*dec)(Object *);
    Object *(*callable)(MethodDef *, Object *, Object *);
    int (*list_set)(Object *, intptr_t, Object *);
    intptr_t (*list_size)(Object *);
} PythonAPI;

#define API_FIELDS(X) \
    X(tuple_get) X(tuple_size) X(type) X(bytes_view) X(buffer_size) X(buffer_data) X(list_get) \
    X(dict_get) X(dict_set) X(dict_del) X(dict_next) X(as_long) X(as_int64) X(from_int64) \
    X(truth) X(compare) X(add) X(error) X(clear_error) X(set_error) \
    X(inc) X(dec) X(callable) X(list_set) X(list_size)

typedef struct {
    intptr_t (*length)(Object *);
    uint32_t (*read)(Object *, intptr_t);
    Object *(*ordinal)(int);
    int (*compare_ascii)(Object *, const char *);
} StringAPI;

typedef struct {
    PythonAPI base;
    StringAPI strings;
} ExtendedAPI;

static PythonAPI py;
static StringAPI unicode;
static atomic_uint api_state;
static atomic_uint unicode_state;

enum {
    NONE, FALSE, TRUE, NULL_VALUE, ZERO, ONE, INT_TYPE, FLOAT_TYPE, STR_TYPE,
    BYTES_TYPE, TYPE_ERROR, LIBRARY, ENV_SIZE, EMPTY_STRING = ENV_SIZE, EXTENDED_ENV_SIZE
};

enum {
    STOP, NOP, CONST, CP, CL, TT, TF, CEQ, CDEQ, CLT, CGT, SETF, SETNF, LNOT, NF,
    JF, JNF, JMP, INC, DEC, ADD, SUB, MUL, LOR, LAND, CHS, NUM, INT,
    CHKINV, SRV, RET, STRING_GPD, STRING_GPI
};

enum { AT_HOST = 1, RETURNED, AT_LIMIT, FELL_OFF, UNAVAILABLE };
enum { RECORD_BYTES = 16, CHECKPOINT_BYTES = 16, PACKET_LIMIT = 4 * 1024 * 1024 };

enum ValueType { OTHER, VOID, NULL_OBJECT, INTEGER, BOOLEAN, FLOAT, STRING, OCTET };

typedef struct {
    Object *bindings[EXTENDED_ENV_SIZE];
} Context;

static Object *owned(Object *value) {
    py.inc(value);
    return value;
}

static inline uint32_t read32(const uint8_t *p) {
    return (uint32_t)p[0] | (uint32_t)p[1] << 8 | (uint32_t)p[2] << 16 | (uint32_t)p[3] << 24;
}

static inline void write32(uint8_t *p, uint32_t value) {
    p[0] = (uint8_t)value;
    p[1] = (uint8_t)(value >> 8);
    p[2] = (uint8_t)(value >> 16);
    p[3] = (uint8_t)(value >> 24);
}

static enum ValueType classify(const Context *ctx, Object *value) {
    if (value == NULL || value == ctx->bindings[NONE])
        return VOID;
    if (value == ctx->bindings[NULL_VALUE])
        return NULL_OBJECT;
    if (value == ctx->bindings[TRUE] || value == ctx->bindings[FALSE])
        return BOOLEAN;
    Object *type = py.type(value);
    if (type == NULL)
        return OTHER;
    enum ValueType kind = type == ctx->bindings[INT_TYPE] ? INTEGER :
        type == ctx->bindings[FLOAT_TYPE] ? FLOAT :
        type == ctx->bindings[STR_TYPE] ? STRING :
        type == ctx->bindings[BYTES_TYPE] ? OCTET : OTHER;
    py.dec(type);
    return kind;
}

static int as_truth(enum ValueType kind, Object *value) {
    if (kind == VOID || kind == NULL_OBJECT)
        return 0;
    if (kind == STRING || kind == OTHER)
        return -1;
    return py.truth(value);
}

static Object *integer(const Context *ctx, enum ValueType kind, Object *value) {
    if (kind == VOID)
        return ctx->bindings[ZERO];
    if (kind == BOOLEAN)
        return ctx->bindings[value == ctx->bindings[TRUE] ? ONE : ZERO];
    return value;
}

static int compare(const Context *ctx, uint32_t op, Object *left, enum ValueType a,
                   Object *right, enum ValueType b) {
    if (a == OTHER || b == OTHER)
        return -1;
    if (op == CDEQ && a != b && !((a == INTEGER || a == BOOLEAN) && (b == INTEGER || b == BOOLEAN)))
        return 0;
    if ((a == NULL_OBJECT || b == NULL_OBJECT) && (op == CEQ || op == CDEQ))
        return a == b;
    int numeric = a <= FLOAT && a != NULL_OBJECT && b <= FLOAT && b != NULL_OBJECT;
    if (!numeric && !(a == b && (a == STRING || (a == OCTET && op <= CDEQ))))
        return -1;
    Object *answer = py.compare(numeric ? integer(ctx, a, left) : left,
                                numeric ? integer(ctx, b, right) : right,
                                op == CLT ? 0 : op == CGT ? 4 : 2);
    if (answer == NULL)
        return -1;
    int flag = py.truth(answer);
    py.dec(answer);
    return flag;
}

static int64_t signed_bits(uint64_t bits) {
    return bits <= INT64_MAX ? (int64_t)bits : -1 - (int64_t)(UINT64_MAX - bits);
}

static Object *arithmetic(const Context *ctx, uint32_t op, Object *left, enum ValueType a,
                          Object *right, enum ValueType b) {
    if (op == ADD && a == b && (a == STRING || a == OCTET))
        return py.add(left, right);
    if (!(a == VOID || a == INTEGER || a == BOOLEAN)
            || ((op == ADD || op == SUB || op == MUL) && !(b == VOID || b == INTEGER || b == BOOLEAN)))
        return NULL;
    left = integer(ctx, a, left);
    int overflow = 0;
    int64_t x = py.as_int64(left, &overflow);
    if (overflow || py.error() != NULL)
        return NULL;
    if (op == INC || op == DEC) {
        if ((op == INC && x == INT64_MAX) || (op == DEC && x == INT64_MIN))
            return NULL;
        return py.from_int64(x + (op == INC ? 1 : -1));
    }
    if (op == CHS)
        return x == INT64_MIN ? NULL : py.from_int64(-x);
    uint64_t y = (uint64_t)py.as_int64(integer(ctx, b, right), &overflow);
    if (overflow || py.error() != NULL)
        return NULL;
    uint64_t bits = op == ADD ? (uint64_t)x + y :
        op == SUB ? (uint64_t)x - y : (uint64_t)x * y;
    return py.from_int64(signed_bits(bits));
}

/* Dict iteration needs no hashing, equality or user callable. Matching
 * the stored key/value references also checks additions and deletions. */
static int mappings_match(Object *guards) {
    intptr_t count = py.tuple_size(guards);
    for (intptr_t i = 0; i < count; ++i) {
        Object *guard = py.tuple_get(guards, i);
        Object *mapping = py.tuple_get(guard, 0), *originals = py.tuple_get(guard, 1);
        intptr_t position = 0;
        Object *key, *value;
        intptr_t remaining = py.tuple_size(originals);
        for (intptr_t j = 0; j < remaining; j += 2) {
            if (!py.dict_next(mapping, &position, &key, &value) ||
                    key != py.tuple_get(originals, j) || value != py.tuple_get(originals, j + 1))
                return 0;
        }
        if (py.dict_next(mapping, &position, &key, &value))
            return 0;
    }
    return count >= 0;
}

/* Exact BMP strings use one code point per TJS UTF-16 unit. Keep the
 * scan bounded, and leave the interpreter's codec and surrogate path intact. */
static Object *string_member(const Context *ctx, Object *registers, Object *keys, Object *pool,
                             uint32_t op, uint32_t operands, intptr_t key_count, intptr_t constants) {
    uint32_t receiver = operands & 0xffff, member = operands >> 16;
    if (receiver >= (uint32_t)key_count)
        return NULL;
    Object *text = py.dict_get(registers, py.tuple_get(keys, receiver));
    if (classify(ctx, text) != STRING)
        return NULL;
    Object *key = NULL;
    if (op == STRING_GPD && member < (uint32_t)constants)
        key = py.list_get(pool, member);
    else if (op == STRING_GPI && member < (uint32_t)key_count)
        key = py.dict_get(registers, py.tuple_get(keys, member));
    enum ValueType kind = classify(ctx, key);
    int64_t index = -1;
    if (kind == STRING) {
        if (unicode.compare_ascii(key, "length") != 0 && unicode.compare_ascii(key, "count") != 0)
            return NULL;
    } else if (kind == INTEGER) {
        int overflow;
        index = py.as_int64(key, &overflow);
        if (overflow)
            index = -1;
    } else {
        return NULL;
    }
    intptr_t length = unicode.length(text);
    if (length < 0 || length > 256 || py.error() != NULL)
        return NULL;
    uint32_t character = 0;
    for (intptr_t i = 0; i < length; ++i) {
        uint32_t unit = unicode.read(text, i);
        if (unit > 0xffff)
            return NULL;
        if (i == index)
            character = unit;
    }
    if (kind == STRING)
        return py.from_int64(length);
    if (index < 0 || index >= length)
        return owned(ctx->bindings[EMPTY_STRING]);
    return unicode.ordinal((int)character);
}

static Object *slice_inner(Object *env, Object *const *args, intptr_t argc, int extended) {
    Context ctx;
    for (intptr_t i = 0; i < (extended ? EXTENDED_ENV_SIZE : ENV_SIZE); ++i)
        ctx.bindings[i] = py.tuple_get(env, i);
    if (argc != 11 && !(extended && argc == 12)) {
        py.set_error(ctx.bindings[TYPE_ERROR], "invalid native bytecode slice arguments");
        return NULL;
    }
    Object *registers = args[3], *returned = owned(args[4]);
    const int exposed = args[9] == ctx.bindings[TRUE];
    const int strings = argc == 12 && args[11] == ctx.bindings[TRUE];
    long pc_input = py.as_long(args[5]), budget_input = py.as_long(args[7]);
    int flag = args[6] == ctx.bindings[TRUE];
    char *code_data;
    intptr_t bytes;
    intptr_t keys = py.tuple_size(args[1]), constants = py.list_size(args[2]);
    if (pc_input < 0 || budget_input < 0 || budget_input > 1000000 ||
            py.bytes_view(args[0], &code_data, &bytes) < 0 || bytes <= 0 || bytes > PACKET_LIMIT ||
            bytes % RECORD_BYTES || pc_input >= bytes / RECORD_BYTES || keys < 0 || constants < 0 ||
            py.buffer_size(args[10]) != CHECKPOINT_BYTES) {
        py.dec(returned);
        if (py.error() == NULL)
            py.set_error(ctx.bindings[TYPE_ERROR], "invalid native bytecode slice program");
        return NULL;
    }
    uint8_t *checkpoint = (uint8_t *)py.buffer_data(args[10]);
    if (checkpoint == NULL) {
        py.dec(returned);
        return NULL;
    }
    uint32_t pc = (uint32_t)pc_input, budget = (uint32_t)budget_input, steps = 0;
    uint32_t count = (uint32_t)(bytes / RECORD_BYTES);
    int status = AT_HOST;
    if (!mappings_match(args[8])) {
        status = UNAVAILABLE;
        goto done;
    }

    /* A host may retain the dictionary through CallArguments.bindings. Dict
     * lookups must never invoke user equality while C owns the checkpoint. */
    if (exposed) {
        intptr_t position = 0;
        Object *key;
        while (py.dict_next(registers, &position, &key, NULL))
            if (classify(&ctx, key) != INTEGER) {
                status = UNAVAILABLE;
                goto done;
            }
    }
    while (pc < count && steps < budget) {
        const uint8_t *row = (const uint8_t *)code_data + RECORD_BYTES * pc;
        uint32_t op = read32(row), next = read32(row + 4), a = read32(row + 8), b = read32(row + 12);
        if (op == STOP || next > count)
            break;
        if (op == RET) {
            ++steps;
            pc = next;
            status = RETURNED;
            break;
        }
        if (op == JMP || op == JF || op == JNF) {
            if (a >= count)
                break;
            if (op == JMP || flag == (op == JF))
                next = a;
        } else if (op == NF) {
            flag = !flag;
        } else if (op != NOP) {
            if (a >= (uint32_t)keys)
                break;
            Object *key = py.tuple_get(args[1], a);
            Object *left = py.dict_get(registers, key), *right = NULL;
            if (py.error() != NULL)
                break;
            enum ValueType left_type = classify(&ctx, left), right_type = VOID;
            if (op == CP || (op >= CEQ && op <= CGT) || (op >= ADD && op <= LAND)) {
                if (b >= (uint32_t)keys)
                    break;
                right = py.dict_get(registers, py.tuple_get(args[1], b));
                if (py.error() != NULL)
                    break;
                if (op != CP)
                    right_type = classify(&ctx, right);
            }
            if (op == SRV) {
                /* The previous return slot could trigger a user finalizer. */
                if (classify(&ctx, returned) == OTHER)
                    break;
                py.dec(returned);
                returned = owned(left == NULL ? ctx.bindings[NONE] : left);
            } else if (op >= TT && op <= CGT) {
                int condition = op >= CEQ ? compare(&ctx, op, left, left_type, right, right_type)
                                         : as_truth(left_type, left);
                if (condition < 0)
                    break;
                flag = op == TF ? !condition : condition;
            } else {
                /* No arbitrary destructor can run before the PC and quota are
                 * committed. Python handles any overwrite of an opaque slot. */
                if (left_type == OTHER)
                    break;
                Object *value = NULL;
                if (op == CONST && b < (uint32_t)constants) {
                    Object *constant = py.list_get(args[2], b);
                    if (constant != NULL && classify(&ctx, constant) != OTHER)
                        value = owned(constant);
                } else if (op == CP)
                    value = owned(right == NULL ? ctx.bindings[NONE] : right);
                else if (op == CL) {
                    if (left != NULL && py.dict_del(registers, key) < 0)
                        break;
                } else if (op == SETF || op == SETNF || op == CHKINV) {
                    int condition = op == CHKINV ? left_type != NULL_OBJECT : flag == (op == SETF);
                    value = owned(ctx.bindings[condition ? ONE : ZERO]);
                } else if (op == LNOT || op == LOR || op == LAND) {
                    int condition = as_truth(left_type, left);
                    if (condition < 0)
                        break;
                    if ((op == LOR && !condition) || (op == LAND && condition))
                        condition = as_truth(right_type, right);
                    if (condition < 0)
                        break;
                    value = owned(ctx.bindings[(op == LNOT ? !condition : condition) ? ONE : ZERO]);
                } else if (op == NUM || op == INT) {
                    if (left_type == VOID || left_type == BOOLEAN || left_type == INTEGER ||
                            (op == NUM && left_type == FLOAT))
                        value = owned(integer(&ctx, left_type, left));
                } else if ((op >= INC && op <= MUL) || op == CHS)
                    value = arithmetic(&ctx, op, left, left_type, right, right_type);
                else if (strings && (op == STRING_GPD || op == STRING_GPI))
                    value = string_member(&ctx, registers, args[1], args[2], op, b, keys, constants);
                if (op != CL) {
                    if (value == NULL)
                        break;
                    int ok = py.dict_set(registers, key, value);
                    py.dec(value);
                    if (ok < 0)
                        break;
                }
            }
        }
        pc = next;
        ++steps;
    }
    if (status != RETURNED) {
        if (pc == count)
            status = FELL_OFF;
        else if (steps == budget)
            status = AT_LIMIT;
    }
done:
    /* Pure exact-type operations may fail on allocation. Resume at the
     * unexecuted instruction, using the same Python error and handler path. */
    if (py.error() != NULL)
        py.clear_error();
    write32(checkpoint, pc);
    write32(checkpoint + 4, (uint32_t)flag);
    write32(checkpoint + 8, steps);
    write32(checkpoint + 12, (uint32_t)status);
    return returned;
}

static Object *slice(Object *env, Object *const *args, intptr_t argc) {
    return slice_inner(env, args, argc, 0);
}

static Object *extended_slice(Object *env, Object *const *args, intptr_t argc) {
    return slice_inner(env, args, argc, 1);
}

static MethodDef slice_def = {
    "_run_tjs_bytecode_slice", (Object *(*)(Object *, Object *))(void (*)(void))slice,
    0x0080, NULL
};

static int bind(const PythonAPI *provider, Object *environment, Object *out, MethodDef *def, intptr_t env_size) {
    if (provider == NULL || environment == NULL || out == NULL)
        return 0;
#define REQUIRE(field) if (provider->field == NULL) return 0;
    API_FIELDS(REQUIRE)
#undef REQUIRE
    unsigned expected = 0;
    if (atomic_compare_exchange_strong(&api_state, &expected, 1)) {
        py = *provider;
        atomic_store_explicit(&api_state, 2, memory_order_release);
    } else {
        if (expected != 2)
            return 0;
#define MATCH(field) if (provider->field != py.field) return 0;
        API_FIELDS(MATCH)
#undef MATCH
    }
    if (py.tuple_size(environment) != env_size || py.list_size(out) != 1)
        return py.error() != NULL ? -1 : 0;
    Object *run = py.callable(def, environment, NULL);
    return run != NULL && py.list_set(out, 0, run) == 0 ? 1 : -1;
}

static MethodDef extended_def = {
    "_run_tjs_bytecode_string_slice", (Object *(*)(Object *, Object *))(void (*)(void))extended_slice,
    0x0080, NULL
};

RPKRKR_TJS_EXPORT int rpkrkr_tjs_host_vm_v1(
    const PythonAPI *provider, uint32_t size, Object *environment, Object *out) {
    return size == sizeof(*provider) ? bind(provider, environment, out, &slice_def, ENV_SIZE) : 0;
}

RPKRKR_TJS_EXPORT int rpkrkr_tjs_host_vm_v2(
    const ExtendedAPI *provider, uint32_t size, Object *environment, Object *out) {
    if (provider == NULL || size != sizeof(*provider) || !provider->strings.length ||
        !provider->strings.read || !provider->strings.ordinal || !provider->strings.compare_ascii)
        return 0;
    unsigned expected = 0;
    if (atomic_compare_exchange_strong(&unicode_state, &expected, 1)) {
        unicode = provider->strings;
        atomic_store_explicit(&unicode_state, 2, memory_order_release);
    } else if (expected != 2 || unicode.length != provider->strings.length ||
               unicode.read != provider->strings.read || unicode.ordinal != provider->strings.ordinal ||
               unicode.compare_ascii != provider->strings.compare_ascii) {
        return 0;
    }
    return bind(&provider->base, environment, out, &extended_def, EXTENDED_ENV_SIZE);
}

