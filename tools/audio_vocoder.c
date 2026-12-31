#include <stdint.h>
#include <string.h>

#if defined(_WIN32)
#define PUBLIC __declspec(dllexport)
#else
#define PUBLIC __attribute__((visibility("default")))
#endif

/* Match the separate binary64 operations in Python's complex multiplication
 * and the binary32 stores in its overlap buffers. */
#pragma STDC FP_CONTRACT OFF

typedef struct {
    double real;
    double imag;
} Complex;

static void fft(int size, Complex *values, const Complex *twiddles) {
    for (int half = 1; half < size; half *= 2) {
        for (int start = 0; start < size; start += 2 * half) {
            for (int j = 0; j < half; ++j) {
                Complex *first = values + start + j;
                Complex *second = first + half;
                const Complex weight = twiddles[j];
                const double real = second->real * weight.real - second->imag * weight.imag;
                const double imag = second->real * weight.imag + second->imag * weight.real;
                second->real = first->real - real;
                second->imag = first->imag - imag;
                first->real += real;
                first->imag += imag;
            }
        }
        twiddles += half;
    }
}

PUBLIC void rpkrkr_pcm_vocoder_forward(int size, const int16_t *samples, const double *window,
                                     const uint32_t *indices, const Complex *twiddles,
                                     Complex *scratch, Complex *bins) {
    for (int i = 0; i < size; ++i) {
        const uint32_t index = indices[i];
        scratch[i] = (Complex){samples[index] * window[index], 0.0};
    }
    fft(size, scratch, twiddles);
    memcpy(bins, scratch, (size / 2 + 1) * sizeof(*bins));
}

PUBLIC void rpkrkr_pcm_vocoder_overlap(int size, const double *window, const uint32_t *indices,
                                     const Complex *twiddles, Complex *scratch, const Complex *bins,
                                     float *output, float *weights, int count) {
    const uint32_t half = size / 2;
    for (int i = 0; i < size; ++i) {
        const uint32_t index = indices[i];
        if (index <= half) {
            scratch[i] = (Complex){bins[index].real, -bins[index].imag};
        } else {
            /* The second half is already conjugated when the inverse starts. */
            scratch[i] = bins[size - index];
        }
    }
    fft(size, scratch, twiddles);
    for (int j = 0; j < count; ++j) {
        const double weight = window[j];
        output[j] = (float)(output[j] + (scratch[j].real / size) * weight);
        weights[j] = (float)(weights[j] + weight * weight);
    }
}

static int16_t quantize(double sample) {
    if (sample <= -32768) return -32768;
    if (sample >= 32767) return 32767;
    int integer = (int)sample;
    const double fraction = sample - integer;
    if (fraction > 0.5 || (fraction == 0.5 && integer % 2)) ++integer;
    if (fraction < -0.5 || (fraction == -0.5 && integer % 2)) --integer;
    return (int16_t)integer;
}

PUBLIC void rpkrkr_pcm_vocoder_finish(const float *output, const float *weights,
                                    int count, int16_t *samples) {
    for (int i = 0; i < count; ++i) {
        samples[i] = weights[i] > 0.01 ? quantize((double)output[i] / weights[i]) : 0;
    }
}
