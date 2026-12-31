#ifndef RPKRKR_TJS_NATIVE_H
#define RPKRKR_TJS_NATIVE_H

#include <stdint.h>

#if defined(_WIN32)
#define RPKRKR_TJS_EXPORT __declspec(dllexport)
#elif defined(__GNUC__) || defined(__clang__)
#define RPKRKR_TJS_EXPORT __attribute__((visibility("default")))
#else
#define RPKRKR_TJS_EXPORT
#endif

#ifdef __cplusplus
extern "C" {
#endif

RPKRKR_TJS_EXPORT uint32_t rpkrkr_tjs_abi(void);
RPKRKR_TJS_EXPORT uint32_t rpkrkr_tjs_escape_c(
    const uint8_t *source, uint32_t source_length,
    uint8_t *output, uint32_t output_capacity);
/* The source evaluator uses a bounded, little-endian execution packet. */
RPKRKR_TJS_EXPORT uint32_t rpkrkr_tjs_eval_run(uint8_t *packet, uint32_t size);

#ifdef __cplusplus
}
#endif

#endif
