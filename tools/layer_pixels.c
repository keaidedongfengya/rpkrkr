#include "layer_pixels.h"

#if __STDC_HOSTED__
#include <stdlib.h>
#include <string.h>
#else
/* Xcode resolves the standard C functions when linking the iOS app. */
void *calloc(size_t count, size_t size);
void free(void *pointer);
void *memcpy(void *destination, const void *source, size_t size);
void *memset(void *destination, int value, size_t size);
#endif


uint32_t rpkrkr_pixels_abi(void)
{
    return 1;
}

#define FLAT_IMAGE_LIMIT UINT32_C(16777216)

int rpkrkr_pixels_alpha_box_u8(uint8_t *dst, const uint8_t *src, uint32_t width,
                               uint32_t height, uint32_t radius)
{
    if (!dst || !src || dst == src || !width || !height || !radius ||
        width > 262144 || height > FLAT_IMAGE_LIMIT / width ||
        radius >= (width > height ? width : height)) {
        return 0;
    }
    uint32_t *columns = calloc(width, sizeof(*columns));
    if (!columns) {
        return 0;
    }
    uint32_t row_end = radius < height ? radius + 1 : height;
    for (uint32_t y = 0; y < row_end; y++) {
        const uint8_t *row = src + (size_t)y * width;
        for (uint32_t x = 0; x < width; x++) {
            columns[x] += row[x];
        }
    }
    uint32_t row_start = 0;
    const uint32_t first_end = radius < width ? radius + 1 : width;
    for (uint32_t y = 0; y < height; y++) {
        uint32_t sum = 0, start = 0, end = first_end;
        for (uint32_t x = 0; x < end; x++) {
            sum += columns[x];
        }
        uint32_t column_height = row_end - row_start;
        for (uint32_t x = 0; x < width; x++) {
            uint32_t count = column_height * (end - start);
            *dst++ = (uint8_t)((sum + count / 2) / count);
            if (x >= radius) {
                sum -= columns[start++];
            }
            if (end < width) {
                sum += columns[end++];
            }
        }
        if (y >= radius) {
            const uint8_t *row = src + (size_t)row_start++ * width;
            for (uint32_t x = 0; x < width; x++) {
                columns[x] -= row[x];
            }
        }
        if (row_end < height) {
            const uint8_t *row = src + (size_t)row_end++ * width;
            for (uint32_t x = 0; x < width; x++) {
                columns[x] += row[x];
            }
        }
    }
    free(columns);
    return 1;
}

static inline int paeth_byte(int a, int b, int c)
{
    int pa = b - c, pb = a - c, pc = pa + pb;
    pa = pa < 0 ? -pa : pa;
    pb = pb < 0 ? -pb : pb;
    pc = pc < 0 ? -pc : pc;
    return pa <= pb && pa <= pc ? a : pb <= pc ? b : c;
}

int rpkrkr_pixels_png_unfilter(uint8_t *dst, const uint8_t *src, uint32_t width, uint32_t height,
                               uint32_t channels, uint32_t depth, uint32_t scale)
{
    if (!dst || !src || dst == src || !width || !height || !channels || channels > 4 ||
        width > FLAT_IMAGE_LIMIT / channels / height ||
        (depth != 8 && (channels != 1 || (depth != 1 && depth != 2 && depth != 4)))) {
        return 0;
    }
    unsigned mask = (1u << depth) - 1;
    if (scale != 1 && scale != 255 / mask) {
        return 0;
    }
    size_t stride = (size_t)width * channels;
    size_t row_bytes = (stride * depth + 7) / 8;
    size_t bpp = depth == 8 ? channels : 1;
    for (uint32_t y = 0; y < height; y++) {
        if (src[y * (row_bytes + 1)] > 4) {
            return 0;
        }
    }
    uint8_t *scratch = depth == 8 ? NULL : calloc(2, row_bytes);
    if (depth != 8 && !scratch) {
        return 0;
    }
    uint8_t *prev = NULL;
    for (uint32_t y = 0; y < height; y++, src += row_bytes + 1, dst += stride) {
        uint8_t *line = scratch ? scratch + (y & 1) * row_bytes : dst;
        const uint8_t *encoded = src + 1;
        unsigned filter = *src;
        if (!prev) {
            /* Up sees only zeroes in the first row, Paeth becomes Sub. */
            filter = filter == 2 ? 0 : filter == 4 ? 1 : filter;
        }
        if (filter != 2) {
            memcpy(line, encoded, row_bytes);
        }
        switch (filter) {
        case 1:
            for (size_t i = bpp; i < row_bytes; i++) {
                line[i] = (uint8_t)(line[i] + line[i - bpp]);
            }
            break;
        case 2:
            for (size_t i = 0; i < row_bytes; i++) {
                line[i] = (uint8_t)(encoded[i] + prev[i]);
            }
            break;
        case 3:
            for (size_t i = 0; i < row_bytes; i++) {
                unsigned a = i >= bpp ? line[i - bpp] : 0;
                unsigned b = prev ? prev[i] : 0;
                line[i] = (uint8_t)(line[i] + ((a + b) >> 1));
            }
            break;
        case 4:
            for (size_t i = 0; i < bpp; i++) {
                line[i] = (uint8_t)(line[i] + prev[i]);
            }
            for (size_t i = bpp; i < row_bytes; i++) {
                line[i] = (uint8_t)(line[i] + paeth_byte(line[i - bpp], prev[i], prev[i - bpp]));
            }
            break;
        }
        if (scratch) {
            unsigned per_byte = 8 / depth;
            for (uint32_t x = 0; x < width; x++) {
                unsigned shift = 8 - depth * (1 + x % per_byte);
                dst[x] = (uint8_t)(((line[x / per_byte] >> shift) & mask) * scale);
            }
        }
        prev = line;
    }
    free(scratch);
    return 1;
}

static inline unsigned bmp_quantize(unsigned value, unsigned levels, unsigned threshold)
{
    unsigned scaled = value * levels;
    return scaled / 255 + (scaled % 255 * 16 > threshold * 255);
}

int rpkrkr_pixels_bmp_dither(uint8_t *dst, const uint8_t *src, uint32_t width, uint32_t height,
                             uint32_t stride)
{
    static const uint8_t dither[4][4] = {
        {0, 12, 2, 14}, {8, 4, 10, 6}, {3, 15, 1, 13}, {11, 7, 9, 5},
    };
    if (!dst || !src || dst == src || !width || !height || width > FLAT_IMAGE_LIMIT / height ||
        stride != ((width + 3) & ~UINT32_C(3))) {
        return 0;
    }
    for (uint32_t y = 0; y < height; y++) {
        uint8_t *row = dst + (size_t)(height - 1 - y) * stride;
        unsigned j = y & 3, gj = (j + 1) & 1;
        for (uint32_t x = 0; x < width; x++, src += 4) {
            unsigned i = x & 3;
            unsigned red = bmp_quantize(src[0], 5, dither[(i + 1) & 1][gj]);
            unsigned green = bmp_quantize(src[1], 6, dither[i][gj]);
            unsigned blue = bmp_quantize(src[2], 5, dither[i][j]);
            row[x] = (uint8_t)(red + 6 * green + 42 * blue);
        }
    }
    return 1;
}


static inline unsigned min_byte(unsigned value)
{
    return value < 255 ? value : 255;
}


static inline unsigned layer_scale(unsigned value, unsigned opacity)
{
    return opacity == 255 ? value : value * opacity >> 8;
}


static inline unsigned lerp_256(unsigned src, unsigned dst, unsigned alpha)
{
    return (src * alpha + dst * (256 - alpha)) >> 8;
}


static inline unsigned rgb_composite(unsigned src, unsigned dst, int operation,
                                     unsigned opacity)
{
    unsigned value;

    switch (operation) {
    case 3:
        return min_byte(dst + layer_scale(src, opacity));
    case 4:
        value = layer_scale(255 - src, opacity);
        return dst > value ? dst - value : 0;
    case 5:
        return dst * (255 - layer_scale(255 - src, opacity)) >> 8;
    case 8:
        value = 255 - layer_scale(src, opacity);
        return min_byte(dst * (value ? 65536 / value : 65536) >> 8);
    case 9:
        value = src < dst ? src : dst;
        break;
    case 10:
        value = src > dst ? src : dst;
        break;
    case 11:
        return 255 - ((255 - dst) * (255 - layer_scale(src, opacity)) >> 8);
    default:
        return dst;
    }
    return opacity == 255 ? value : lerp_256(value, dst, opacity);
}


static inline unsigned rgb_blit(unsigned src, unsigned dst, int operation,
                                unsigned opacity)
{
    unsigned value;

    switch (operation) {
    case 3:
        value = min_byte(src + dst);
        break;
    case 9:
        value = src < dst ? src : dst;
        break;
    case 10:
        value = src > dst ? src : dst;
        break;
    default:
        return dst;
    }
    return (value * opacity + dst * (255 - opacity) + 127) / 255;
}


static inline void rgb_pixel(uint8_t *dst, const uint8_t *src, int operation,
                             unsigned opacity, int composite)
{
    for (size_t channel = 0; channel < 3; channel++) {
        dst[channel] = composite ? rgb_composite(src[channel], dst[channel], operation, opacity)
                                 : rgb_blit(src[channel], dst[channel], operation, opacity);
    }
}


static void rgb_composite_dodge(uint8_t *dst, size_t dst_stride, const uint8_t *src,
                                size_t src_stride, size_t width, size_t height, unsigned opacity)
{
    if (!opacity || !width || !height) {
        return;
    }
    /* The fixed-point reciprocal depends only on the source channel and
     * rectangle opacity. Keep the original integer truncation and saturation. */
    unsigned reciprocal[256];
    for (unsigned value = 0; value < 256; value++) {
        unsigned divisor = 255 - layer_scale(value, opacity);
        reciprocal[value] = divisor ? 65536 / divisor : 65536;
    }
    for (size_t y = 0; y < height; y++) {
        uint8_t *dest = dst + y * dst_stride;
        const uint8_t *source = src + y * src_stride;
        for (size_t x = 0; x < width; x++, dest += 4, source += 4) {
            for (size_t channel = 0; channel < 3; channel++) {
                dest[channel] = min_byte(dest[channel] * reciprocal[source[channel]] >> 8);
            }
        }
    }
}


void rpkrkr_pixels_rgb(uint8_t *dst, size_t dst_stride, const uint8_t *src, size_t src_stride,
                       size_t width, size_t height, int operation, int opacity, int composite)
{
    if (composite && operation == 8 && (unsigned)opacity <= 255) {
        rgb_composite_dodge(dst, dst_stride, src, src_stride, width, height, (unsigned)opacity);
        return;
    }
    for (size_t y = 0; y < height; y++) {
        uint8_t *dest = dst + y * dst_stride;
        const uint8_t *source = src + y * src_stride;

        for (size_t x = 0; x < width; x++) {
            rgb_pixel(dest + x * 4, source + x * 4, operation, (unsigned)opacity, composite);
        }
    }
}


static inline unsigned photoshop_overlay(unsigned src, unsigned dst)
{
    unsigned product = src * dst >> 7;
    return dst < 128 ? product : 2 * (src + dst) - 255 - product;
}


static inline unsigned photoshop_color(unsigned src, unsigned dst, int operation)
{
    switch (operation) {
    case 13:
        return src;
    case 14:
        return min_byte(src + dst);
    case 15:
        return src + dst > 255 ? src + dst - 255 : 0;
    case 16:
        return src * dst >> 8;
    case 17:
        return src + dst - (src * dst >> 8);
    case 18:
        return photoshop_overlay(src, dst);
    case 19:
        return photoshop_overlay(dst, src);
    case 21:
    case 22:
        return 255 - src <= dst ? 255 : dst * 255 / (255 - src);
    case 23:
        return src <= 255 - dst ? 0 : 255 - (255 - dst) * 255 / src;
    case 24:
        return src > dst ? src : dst;
    case 25:
        return src < dst ? src : dst;
    case 26:
    case 27:
        return src > dst ? src - dst : dst - src;
    case 28:
        return src + dst - (src * dst >> 7);
    default:
        return dst;
    }
}


void rpkrkr_pixels_photoshop(uint8_t *dst, size_t dst_stride, const uint8_t *src, size_t src_stride,
                             size_t width, size_t height, int operation, int opacity)
{
    if (opacity == 0) {
        return;
    }
    /* Dodge5 and Difference5 scale the source before applying the mode. */
    int scale_source = operation == 22 || operation == 27;
    for (size_t y = 0; y < height; y++) {
        uint8_t *dest = dst + y * dst_stride;
        const uint8_t *source = src + y * src_stride;
        for (size_t x = 0; x < width; x++, dest += 4, source += 4) {
            unsigned alpha = layer_scale(source[3] >> 1, (unsigned)opacity);
            if (!alpha) {
                continue;
            }
            for (size_t channel = 0; channel < 3; channel++) {
                unsigned below = dest[channel];
                unsigned above = source[channel];
                if (scale_source) {
                    dest[channel] = photoshop_color(above * alpha >> 7, below, operation);
                } else {
                    unsigned mixed = photoshop_color(above, below, operation);
                    /* Rearranged interpolation avoids shifting a negative signed delta. */
                    dest[channel] = min_byte((mixed * alpha + below * (128 - alpha)) >> 7);
                }
            }
        }
    }
}


void rpkrkr_pixels_photoshop_soft_light(uint8_t *dst, size_t dst_stride, const uint8_t *src,
                                       size_t src_stride, size_t width, size_t height, int opacity,
                                       const uint8_t table[256 * 256])
{
    if (opacity == 0) {
        return;
    }
    for (size_t y = 0; y < height; y++) {
        uint8_t *dest = dst + y * dst_stride;
        const uint8_t *source = src + y * src_stride;
        for (size_t x = 0; x < width; x++, dest += 4, source += 4) {
            unsigned alpha = layer_scale(source[3] >> 1, (unsigned)opacity);
            if (!alpha) {
                continue;
            }
            for (size_t channel = 0; channel < 3; channel++) {
                unsigned below = dest[channel];
                unsigned mixed = table[((unsigned)source[channel] << 8) | below];
                dest[channel] = (mixed * alpha + below * (128 - alpha)) >> 7;
            }
        }
    }
}


static inline int uniform_alpha(const uint8_t *source, size_t width, unsigned alpha)
{
    for (size_t x = 1; x < width; x++) {
        if (source[x * 4 + 3] != alpha) {
            return 0;
        }
    }
    return 1;
}


void rpkrkr_pixels_opaque_over(uint8_t *dst, size_t dst_stride, const uint8_t *src,
                               size_t src_stride, size_t width, size_t height,
                               size_t target_x, int opacity)
{
    if (!width || !opacity) {
        return;
    }
    for (size_t y = 0; y < height; y++) {
        uint8_t *dest = dst + y * dst_stride;
        const uint8_t *source = src + y * src_stride;

        if (source[3] == 0 && uniform_alpha(source, width, 0)) {
            continue;
        }
        if (source[3] == 255 && uniform_alpha(source, width, 255)) {
            if (opacity == 255) {
                memcpy(dest, source, width * 4);
            } else {
                unsigned alpha = 255 * (unsigned)opacity >> 8;
                for (size_t i = 0; i < width * 4; i++) {
                    dest[i] = lerp_256(source[i], dest[i], alpha);
                }
            }
            continue;
        }
        for (size_t x = 0; x < width; x++) {
            uint8_t *d = dest + x * 4;
            const uint8_t *s = source + x * 4;
            unsigned alpha = s[3];

            if (opacity != 255) {
                alpha = alpha * (unsigned)opacity >> 8;
                for (size_t channel = 0; channel < 4; channel++) {
                    d[channel] = lerp_256(s[channel], d[channel], alpha);
                }
                continue;
            }
            if (alpha == 0) {
                continue;
            }
            if (alpha == 255) {
                /* Partial groups at the clip boundary are independent pixels. */
                size_t align = (target_x + x) & 3;
                if (x < align || width - (x - align) < 4) {
                    memcpy(d, s, 4);
                    continue;
                }
                const uint8_t *block = s - align * 4;
                if ((block[3] & block[7] & block[11] & block[15]) == 255) {
                    memcpy(d, s, 4);
                    continue;
                }
            }
            for (size_t channel = 0; channel < 3; channel++) {
                d[channel] = lerp_256(s[channel], d[channel], alpha);
            }
        }
    }
}


static inline void straight_over(uint8_t *dst, const uint8_t *src, unsigned alpha)
{
    unsigned dest_alpha = dst[3];
    if (!alpha) {
        if (!dest_alpha) {
            memset(dst, 0, 4);
        }
        return;
    }
    if (alpha == 255 || !dest_alpha) {
        memcpy(dst, src, 3);
        dst[3] = alpha;
        return;
    }
    if (dest_alpha == 255) {
        for (size_t channel = 0; channel < 3; channel++) {
            dst[channel] = (src[channel] * alpha + dst[channel] * (255 - alpha) + 127) / 255;
        }
        return;
    }

    unsigned source_weight = alpha * 255;
    unsigned dest_weight = dest_alpha * (255 - alpha);
    unsigned total = source_weight + dest_weight;
    for (size_t channel = 0; channel < 3; channel++) {
        dst[channel] = (src[channel] * source_weight + dst[channel] * dest_weight + total / 2) / total;
    }
    dst[3] = (total + 127) / 255;
}


static inline void alpha_pixel(uint8_t *dst, const uint8_t *src, unsigned opacity)
{
    /* A transparent input masks the whole operation, including hidden RGB. */
    if (src[3]) {
        straight_over(dst, src, (src[3] * opacity + 127) / 255);
    }
}


void rpkrkr_pixels_alpha(uint8_t *dst, size_t dst_stride, const uint8_t *src, size_t src_stride,
                         size_t width, size_t height, int opacity)
{
    for (size_t y = 0; y < height; y++) {
        uint8_t *dest = dst + y * dst_stride;
        const uint8_t *source = src + y * src_stride;

        for (size_t x = 0; x < width; x++) {
            alpha_pixel(dest + x * 4, source + x * 4, (unsigned)opacity);
        }
    }
}


static inline void fixed_point_over(uint8_t *dst, const uint8_t *src, unsigned alpha)
{
    unsigned dest_alpha = dst[3];
    unsigned combined = alpha * 255 + dest_alpha * (255 - alpha);
    unsigned weight = dest_alpha ? alpha * 65025 / combined : 255;
    for (size_t channel = 0; channel < 3; channel++) {
        dst[channel] = lerp_256(src[channel], dst[channel], weight);
    }
    dst[3] = 255 - (255 - alpha) * (255 - dest_alpha) / 255;
}


void rpkrkr_pixels_over(uint8_t *dst, size_t dst_stride, const uint8_t *src, size_t src_stride,
                        size_t width, size_t height, int opacity, int fixed_point)
{
    if (!width || (fixed_point && !opacity)) {
        return;
    }
    for (size_t y = 0; y < height; y++) {
        uint8_t *dest = dst + y * dst_stride;
        const uint8_t *source = src + y * src_stride;
        if (fixed_point) {
            for (size_t x = 0; x < width; x++, dest += 4, source += 4) {
                unsigned alpha = layer_scale(source[3], (unsigned)opacity);
                if (alpha) {
                    fixed_point_over(dest, source, alpha);
                }
            }
        } else if (opacity == 255 && source[3] == 255 && uniform_alpha(source, width, 255)) {
            memcpy(dest, source, width * 4);
        } else {
            for (size_t x = 0; x < width; x++, dest += 4, source += 4) {
                straight_over(dest, source, source[3] * (unsigned)opacity / 255);
            }
        }
    }
}


static inline unsigned rounded_alpha_scale(unsigned value, unsigned alpha)
{
    return (value * alpha + 127) / 255;
}

void rpkrkr_pixels_mask(uint8_t *dst, size_t dst_stride, const uint8_t *mask, size_t mask_stride,
                        size_t width, size_t height, size_t mask_step, int operation)
{
    for (size_t y = 0; y < height; y++) {
        uint8_t *out = dst + y * dst_stride;
        const uint8_t *in = mask + y * mask_stride;
        if (operation == 0) {
            for (size_t x = 0; x < width; x++) {
                out[x * 4 + 3] = in[x * mask_step];
            }
        } else if (operation == 1) {
            for (size_t x = 0; x < width; x++) {
                out[x * 4 + 3] = rounded_alpha_scale(out[x * 4 + 3], in[x * mask_step]);
            }
        } else if (operation == 2) {
            for (size_t x = 0; x < width; x++) {
                unsigned opacity = in[x * mask_step];
                for (size_t channel = 0; channel < 4; channel++) {
                    out[x * 4 + channel] = rounded_alpha_scale(out[x * 4 + channel], opacity);
                }
            }
        }
    }
}


static inline void glyph_paint_mask_pixel(uint8_t *dst, const uint8_t rgb[4], unsigned coverage,
                                          int opacity, int face, int hold_alpha)
{
    if (!coverage) {
        return;
    }
    if (opacity < 0) {
        dst[3] = dst[3] * (255 - coverage * (unsigned)-opacity / 255) / 255;
        return;
    }
    unsigned alpha = rounded_alpha_scale(coverage, (unsigned)opacity);
    if (face == 0) {
        straight_over(dst, rgb, alpha);
    } else if (face == 4) {
        for (size_t channel = 0; channel < 3; channel++) {
            dst[channel] = rounded_alpha_scale(rgb[channel], alpha)
                         + rounded_alpha_scale(dst[channel], 255 - alpha);
        }
        if (!hold_alpha) {
            dst[3] = alpha + rounded_alpha_scale(dst[3], 255 - alpha);
        }
    } else {
        for (size_t channel = 0; channel < 3; channel++) {
            dst[channel] = (rgb[channel] * alpha + dst[channel] * (255 - alpha) + 127) / 255;
        }
    }
}


static inline void glyph_paint_bitmap_pixel(uint8_t *dst, const uint8_t rgb[4], unsigned coverage,
                                            int opacity, int face, int hold_alpha, int levels,
                                            unsigned divisor, const uint8_t *weights)
{
    unsigned shift = levels == 256 ? 8 : 6;
    unsigned range = 1u << shift;
    unsigned maximum = (unsigned)levels - 1;
    coverage = coverage < maximum ? coverage : maximum;
    unsigned dest_alpha = dst[3];
    if (opacity < 0) {
        unsigned erase = (unsigned)-opacity;
        if (erase == 255) {
            dst[3] = dest_alpha * (maximum - coverage) >> shift;
        } else {
            unsigned factor = (shift == 8 ? 65535 : 16384) - coverage * (erase + (erase >> 7));
            dst[3] = dest_alpha * factor >> (shift + 8);
        }
        return;
    }
    coverage = layer_scale(coverage, (unsigned)opacity);
    unsigned src_alpha = levels == 256 ? coverage : min_byte(coverage * 4);
    if (face == 0) {
        unsigned weight = weights[coverage * 256 + dest_alpha];
        for (size_t channel = 0; channel < 3; channel++) {
            dst[channel] = lerp_256(rgb[channel], dst[channel], weight);
        }
        dst[3] = 255 - (255 - src_alpha) * (255 - dest_alpha) / divisor;
    } else if (face == 1) {
        for (size_t channel = 0; channel < 3; channel++) {
            dst[channel] = (rgb[channel] * coverage + dst[channel] * (range - coverage)) >> shift;
        }
        if (!hold_alpha) {
            dst[3] = dest_alpha * (range - coverage) >> shift;
        }
    } else {
        for (size_t channel = 0; channel < 3; channel++) {
            unsigned dest = dst[channel];
            dst[channel] = min_byte(dest - (dest * coverage >> shift) + (rgb[channel] * coverage >> shift));
        }
        dst[3] = min_byte(dest_alpha + src_alpha - (dest_alpha * coverage >> shift));
    }
}


static void glyph_paint_aligned_row(uint8_t *dst, const uint8_t *mask, size_t width, size_t alignment,
                                    const uint8_t rgb[4], const uint8_t *weights)
{
    size_t first = (4 - alignment) & 3;
    if (first > width) {
        first = width;
    }
    size_t end = width - ((width - first) & 3);
    size_t x = 0;
    for (; x < first; x++) {
        if (mask[x]) {
            glyph_paint_bitmap_pixel(dst + x * 4, rgb, mask[x], 255, 0, 0, 65, 255, weights);
        }
    }
    for (; x < end; x += 4) {
        const uint8_t *group = mask + x;
        if (!(group[0] | group[1] | group[2] | group[3])) {
            continue;
        }
        if (group[0] == 64 && group[1] == 64 && group[2] == 64 && group[3] == 64) {
            for (size_t lane = 0; lane < 4; lane++) {
                memcpy(dst + (x + lane) * 4, rgb, 4);
            }
            continue;
        }
        for (size_t lane = 0; lane < 4; lane++) {
            glyph_paint_bitmap_pixel(dst + (x + lane) * 4, rgb, group[lane], 255, 0, 0, 65, 256, weights);
        }
    }
    for (; x < width; x++) {
        if (mask[x]) {
            glyph_paint_bitmap_pixel(dst + x * 4, rgb, mask[x], 255, 0, 0, 65, 255, weights);
        }
    }
}


void rpkrkr_pixels_glyph_paint(uint8_t *dst, size_t dst_stride, const uint8_t *mask, size_t mask_stride,
                               size_t width, size_t height, size_t target_alignment, uint32_t color,
                               int opacity, int face, int hold_alpha, int levels, const uint8_t *weights)
{
    uint8_t rgb[4] = {color >> 16, color >> 8, color, 255};
    for (size_t y = 0; y < height; y++) {
        uint8_t *dest = dst + y * dst_stride;
        const uint8_t *coverage = mask + y * mask_stride;
        if (levels == 65 && face == 0 && opacity == 255) {
            size_t alignment = (target_alignment + y * (dst_stride / 4)) & 3;
            glyph_paint_aligned_row(dest, coverage, width, alignment, rgb, weights);
        } else if (levels) {
            for (size_t x = 0; x < width; x++) {
                glyph_paint_bitmap_pixel(dest + x * 4, rgb, coverage[x], opacity, face, hold_alpha,
                                         levels, 255, weights);
            }
        } else {
            for (size_t x = 0; x < width; x++) {
                glyph_paint_mask_pixel(dest + x * 4, rgb, coverage[x], opacity, face, hold_alpha);
            }
        }
    }
}


static inline unsigned glyph_shadow_weight(int x, int y, int radius)
{
    int dx = x > radius ? x - radius : radius - x;
    int dy = y > radius ? y - radius : radius - y;
    int major = dx > dy ? dx : dy;
    int minor = dx < dy ? dx : dy;
    int scaled_minor = minor + (minor >> 1);
    int distance = major - (major >> 5) - (major >> 7) + (scaled_minor >> 2) + (scaled_minor >> 6);
    return distance <= radius ? (unsigned)(radius + 1 - distance) : 0;
}


static inline int64_t glyph_shadow_shift(int64_t value, unsigned bits)
{
    return value < 0 ? -1 - ((-1 - value) >> bits) : value >> bits;
}


void rpkrkr_pixels_glyph_shadow(uint8_t *dst, const uint8_t *mask, size_t width, size_t height,
                                int radius, int level, int maximum)
{
    int spread = radius * 2;
    size_t out_width = width + (size_t)spread;
    memset(dst, 0, out_width * (height + (size_t)spread));
    if (!level) {
        return;
    }
    unsigned total = 0;
    unsigned peak = 0;
    for (size_t i = 0; i < width * height; i++) {
        if (mask[i] > peak) {
            peak = mask[i];
        }
    }
    if (!peak) {
        return;
    }
    for (int y = 0; y <= spread; y++) {
        for (int x = 0; x <= spread; x++) {
            total += glyph_shadow_weight(x, y, radius);
        }
    }
    unsigned normalization = (1u << 18) / total;
    if (!normalization) {
        return;
    }
    for (int y = 0; y <= spread; y++) {
        for (int x = 0; x <= spread; x++) {
            int64_t factor = glyph_shadow_shift((int64_t)glyph_shadow_weight(x, y, radius) * normalization * level, 8);
            if (factor >= 0 && peak * factor < (1 << 18)) {
                continue;
            }
            int64_t lookup[256];
            for (unsigned i = 0; i <= peak; i++) {
                int64_t value = glyph_shadow_shift(i * factor, 18);
                lookup[i] = value < maximum ? value : maximum;
            }
            int saturate = level > 255 || factor < 0;
            for (size_t row = 0; row < height; row++) {
                uint8_t *dest = dst + ((size_t)y + row) * out_width + (size_t)x;
                const uint8_t *source = mask + row * width;
                for (size_t column = 0; column < width; column++) {
                    int64_t value = dest[column] + lookup[source[column]];
                    dest[column] = (uint8_t)(saturate && value > maximum ? maximum : value);
                }
            }
        }
    }
}


void rpkrkr_pixels_additive(uint8_t *dst, size_t dst_stride, const uint8_t *src, size_t src_stride,
                            size_t width, size_t height, int opacity, int keep_alpha)
{
    if (opacity == 0) {
        return;
    }
    for (size_t y = 0; y < height; y++) {
        uint8_t *dest = dst + y * dst_stride;
        const uint8_t *source = src + y * src_stride;
        for (size_t x = 0; x < width; x++, dest += 4, source += 4) {
            unsigned alpha = rounded_alpha_scale(source[3], (unsigned)opacity);
            unsigned remaining = 255 - alpha;

            /* Additive RGB still contributes when the source alpha byte is zero. */
            for (size_t channel = 0; channel < 3; channel++) {
                unsigned above = rounded_alpha_scale(source[channel], (unsigned)opacity);
                unsigned below = rounded_alpha_scale(dest[channel], remaining);
                dest[channel] = min_byte(above + below);
            }
            if (!keep_alpha) {
                dest[3] = alpha + rounded_alpha_scale(dest[3], remaining);
            }
        }
    }
}


void rpkrkr_pixels_layer_alpha_over_fixed(uint8_t *dst, size_t dst_stride, const uint8_t *src,
                                          size_t src_stride, size_t width, size_t height, int opacity)
{
    if (!width || !height || !opacity) {
        return;
    }
    for (size_t y = 0; y < height; y++) {
        uint8_t *dest = dst + y * dst_stride;
        const uint8_t *source = src + y * src_stride;
        for (size_t x = 0; x < width; x++, dest += 4, source += 4) {
            /* Bitmap blending tests the fixed-point coverage before compositing. */
            if (!layer_scale(source[3], (unsigned)opacity)) {
                continue;
            }
            unsigned alpha = rounded_alpha_scale(source[3], (unsigned)opacity);
            unsigned remaining = 255 - alpha;
            for (size_t channel = 0; channel < 3; channel++) {
                unsigned above = rounded_alpha_scale(source[channel], alpha);
                dest[channel] = min_byte(above + rounded_alpha_scale(dest[channel], remaining));
            }
            dest[3] = (uint8_t)(alpha + rounded_alpha_scale(dest[3], remaining));
        }
    }
}


static inline uint32_t load_rgba(const uint8_t *src)
{
    return (uint32_t)src[0] | (uint32_t)src[1] << 8 | (uint32_t)src[2] << 16 | (uint32_t)src[3] << 24;
}


static inline void store_rgba(uint8_t *dst, uint32_t color)
{
    dst[0] = (uint8_t)color;
    dst[1] = (uint8_t)(color >> 8);
    dst[2] = (uint8_t)(color >> 16);
    dst[3] = (uint8_t)(color >> 24);
}


static inline uint32_t lerp_packed_rgba(uint32_t first, uint32_t second, uint32_t ratio,
                                       const uint8_t *coverage)
{
    if (first == second || (!ratio && !coverage)) {
        return first;
    }
    const uint32_t a = first >> 24, b = second >> 24;
    if (coverage) {
        ratio += ratio > 127;
    }
    const uint32_t alpha = lerp_256(b, a, ratio);
    if (coverage) {
        ratio = coverage[((b * ratio) & 0xff00) + (a * (256 - ratio) >> 8)];
    }
    const uint32_t rb = 0xff00ff, g = 0xff00;
    /* Unsigned weights preserve floor rounding for negative color deltas. */
    return (alpha << 24) | (lerp_256(second & rb, first & rb, ratio) & rb)
                         | (lerp_256(second & g, first & g, ratio) & g);
}


int rpkrkr_pixels_mapped_lerp(uint8_t *dst, const uint8_t *first, const uint8_t *second,
                              int32_t width, int32_t height, int32_t left, int32_t top,
                              int32_t right, int32_t bottom, int32_t origin_x, int32_t origin_y,
                              int32_t effect_width, const int32_t *columns, const int32_t *rows,
                              uint32_t background, uint32_t ratio, const uint8_t *coverage)
{
    if (width <= 0 || height <= 0 || (uint64_t)width * height > 16777216u || ratio > 255
        || left < 0 || top < 0 || left >= right || top >= bottom || right > effect_width
        || (int64_t)left + origin_x < 0 || (int64_t)right + origin_x > width
        || (int64_t)top + origin_y < 0 || (int64_t)bottom + origin_y > height) {
        return 0;
    }
    const size_t stride = (size_t)width * 4;
    const size_t row_bytes = (size_t)(right - left) * 4;
    int32_t last_y = 0, last_delta = 0;
    dst += (size_t)((int64_t)top + origin_y) * stride + (size_t)((int64_t)left + origin_x) * 4;
    for (int32_t y = top; y < bottom; y++) {
        uint8_t *dest = dst + (size_t)(y - top) * stride;
        const int32_t sample_y = rows[(size_t)(y - top) * 2];
        const int32_t delta = rows[(size_t)(y - top) * 2 + 1];
        if (y > top && sample_y == last_y && delta == last_delta) {
            memcpy(dest, dest - stride, row_bytes);
            continue;
        }
        last_y = sample_y;
        last_delta = delta;
        const int64_t iy = (int64_t)sample_y + origin_y;
        int64_t last_x = 0;
        uint32_t pixel = 0;
        for (int32_t x = left; x < right; x++, dest += 4) {
            const int64_t sample_x = (int64_t)columns[x - left] + delta;
            if (x == left || sample_x != last_x) {
                const int64_t ix = sample_x + origin_x;
                pixel = background;
                if (sample_x >= 0 && sample_x < effect_width) {
                    pixel = 0;
                    if (ix >= 0 && ix < width && iy >= 0 && iy < height) {
                        const size_t offset = (size_t)iy * stride + (size_t)ix * 4;
                        pixel = lerp_packed_rgba(load_rgba(first + offset), load_rgba(second + offset),
                                                ratio, coverage);
                    }
                }
                last_x = sample_x;
            }
            store_rgba(dest, pixel);
        }
    }
    return 1;
}


/* Arithmetic right shift with an explicitly specified negative result. */
static int64_t extrans_floor_shift(int64_t n, unsigned bits)
{
    return n >= 0 ? n >> bits : -1 - ((-1 - n) >> bits);
}

static int extrans_inside_clip(int32_t width, int32_t height, int32_t left, int32_t top,
                       int32_t right, int32_t bottom, int32_t ox, int32_t oy)
{
    return width > 0 && height > 0 && (uint64_t)width * height <= 16777216u
        && left >= 0 && left < right && top >= 0 && top < bottom
        && (int64_t)left + ox >= 0 && (int64_t)right + ox <= width
        && (int64_t)top + oy >= 0 && (int64_t)bottom + oy <= height;
}

static uint32_t extrans_sample(const uint8_t *plane, int32_t width, int32_t height, int64_t x, int64_t y)
{
    return x >= 0 && x < width && y >= 0 && y < height
         ? load_rgba(plane + ((size_t)y * width + (size_t)x) * 4) : 0;
}

/* Descriptor layout: y, begin, end, source x/y, step x/y, plane, gloss. */
int rpkrkr_pixels_extrans_spans(uint8_t *dst, const uint8_t *first, const uint8_t *second,
    int32_t width, int32_t height, int32_t left, int32_t top, int32_t right, int32_t bottom,
    int32_t ox, int32_t oy, int32_t effect_width, int32_t effect_height, uint32_t color,
    uint32_t white, int32_t wrap, const int32_t *records, int32_t count)
{
    if (!extrans_inside_clip(width, height, left, top, right, bottom, ox, oy)
        || effect_width < right || effect_height < bottom
        || (uint64_t)effect_width * effect_height > 16777216u || !dst || !first || !second || dst == first || dst == second
        || count < 0 || count > 524288 || (count && !records) || (wrap != 0 && wrap != 1)) {
        return 0;
    }
    for (int32_t i = 0; i < count; i++) {
        const int32_t *s = records + (size_t)i * 9;
        if (s[0] < top || s[0] >= bottom || s[1] < left || s[1] >= s[2]
            || s[2] > right || (unsigned)s[7] > 1 || (unsigned)s[8] > 255) {
            return 0;
        }
    }
    for (int32_t y = top; y < bottom; y++) {
        uint8_t *row = dst + ((size_t)(y + oy) * width + (size_t)(left + ox)) * 4;
        for (int32_t x = left; x < right; x++, row += 4) {
            store_rgba(row, color);
        }
    }
    for (int32_t i = 0; i < count; i++) {
        const int32_t *s = records + (size_t)i * 9;
        uint8_t *out = dst + ((size_t)(s[0] + oy) * width + (size_t)(s[1] + ox)) * 4;
        const uint8_t *src = s[7] ? second : first;
        int64_t fx = s[3], fy = s[4];
        const int32_t dx = s[5], dy = s[6], gloss = s[8];
        const int64_t sx = extrans_floor_shift(fx, 16), sy = extrans_floor_shift(fy, 16);
        const int32_t n = s[2] - s[1];
        if (!gloss && dx == 65536 && dy == 0
            && (!wrap || (sx >= 0 && sx + n <= effect_width && sy >= 0 && sy < effect_height))
            && sx + ox >= 0 && sx + ox + n <= width && sy + oy >= 0 && sy + oy < height) {
            memcpy(out, src + ((size_t)(sy + oy) * width + (size_t)(sx + ox)) * 4, (size_t)n * 4);
            continue;
        }
        for (int32_t x = s[1]; x < s[2]; x++, out += 4, fx += dx, fy += dy) {
            int64_t sx = extrans_floor_shift(fx, 16), sy = extrans_floor_shift(fy, 16);
            if (wrap) {
                /* KiriKiri's turn sampler treats the effect as a single linear bitmap. */
                if (sx < 0 || sx >= effect_width) {
                    sy += sx / effect_width;
                    sx %= effect_width;
                    if (sx < 0) {
                        sx += effect_width;
                        sy--;
                    }
                }
                if (sy < 0 || sy >= effect_height) {
                    continue;
                }
            }
            uint32_t pixel = extrans_sample(src, width, height, sx + ox, sy + oy);
            if (gloss) {
                pixel = lerp_packed_rgba(pixel, white, gloss, NULL);
            }
            store_rgba(out, pixel);
        }
    }
    return 1;
}

static uint32_t extrans_ripple_mmx(uint32_t first, uint32_t second, int32_t ratio)
{
    uint32_t result = 0;
    /* The legacy MMX path quantizes the signed delta before doubling it. */
    for (int shift = 0; shift < 32; shift += 8) {
        int32_t a = first >> shift & 255u, b = second >> shift & 255u;
        int32_t c = a + 2 * extrans_floor_shift((b - a) * ratio, 9);
        result |= (uint32_t)(c >= 0 ? c : 0) << shift;
    }
    return result;
}

int rpkrkr_pixels_extrans_ripple(uint8_t *dst, const uint8_t *first, const uint8_t *second,
    int32_t width, int32_t height, int32_t left, int32_t top, int32_t right, int32_t bottom,
    int32_t ox, int32_t oy, int32_t w, int32_t h, int32_t cx, int32_t cy, uint32_t ratio,
    int32_t transparent, int32_t margin, uint32_t mask, const uint32_t *grid, const int32_t *moves)
{
    if (!extrans_inside_clip(width, height, left, top, right, bottom, ox, oy)
        || w < right || h < bottom || cx < 0 || cx >= w || cy < 0 || cy >= h
        || (uint64_t)w * h > 16777216u || ratio > 255 || margin < 0 || (unsigned)transparent > 1
        || !dst || !first || !second || dst == first || dst == second || !grid || !moves
        || (mask != 511 && mask != 1023 && mask != 2047 && mask != 4095)) {
        return 0;
    }
    const int32_t grid_width = cx > w - cx ? cx : w - cx;
    for (int32_t y = top; y < bottom; y++) {
        uint8_t *row = dst + ((size_t)(y + oy) * width + (size_t)(left + ox)) * 4;
        int32_t gy = y < cy ? cy - y - 1 : y - cy;
        const uint32_t *map = grid + (size_t)gy * grid_width;
        const int mmx_y = transparent && y >= margin && y < h - margin;
        for (int32_t x = left; x < right; x++, row += 4) {
            int32_t gx = x < cx ? cx - x - 1 : x - cx;
            const int32_t *move = moves + (map[gx] & mask) * 2;
            int64_t sx = x < cx ? (int64_t)x + move[0] : (int64_t)x - move[0];
            int64_t sy = y < cy ? (int64_t)y + move[1] : (int64_t)y - move[1];
            sx = sx < 0 ? -sx : sx;
            sy = sy < 0 ? -sy : sy;
            sx = sx >= w ? 2 * (int64_t)w - sx - 1 : sx;
            sy = sy >= h ? 2 * (int64_t)h - sy - 1 : sy;
            uint32_t a = extrans_sample(first, width, height, sx + ox, sy + oy);
            uint32_t b = extrans_sample(second, width, height, sx + ox, sy + oy);
            const int mmx = mmx_y && x >= margin && x < w - margin;
            uint32_t color = mmx ? extrans_ripple_mmx(a, b, ratio) : lerp_packed_rgba(a, b, ratio, NULL);
            if (transparent && !mmx) {
                color &= 0xffffffu;
            }
            store_rgba(row, color);
        }
    }
    return 1;
}


void rpkrkr_pixels_color_key(uint8_t *data, size_t count, uint32_t rgb)
{
    const uint8_t red = rgb >> 16, green = rgb >> 8, blue = rgb;
    for (size_t i = 0; i < count; ++i, data += 4) {
        if (data[0] == red && data[1] == green && data[2] == blue) {
            data[3] = 0;
        }
    }
}


uint32_t rpkrkr_pixels_diff_rgba(uint8_t *target, const uint8_t *reference, uint32_t width,
                               uint32_t height, int mode, uint32_t same, uint32_t changed,
                               uint32_t bounds[4])
{
    uint32_t count = 0, left = width, top = height, right = 0, bottom = 0;
    for (uint32_t y = 0; y < height; ++y) {
        for (uint32_t x = 0; x < width; ++x, target += 4, reference += 4) {
            const int hit = (target[3] || reference[3]) &&
                (target[0] != reference[0] || target[1] != reference[1] ||
                 target[2] != reference[2] || target[3] != reference[3]);
            count += (uint32_t)hit;
            if (mode == 1 && hit) {
                if (x < left) left = x;
                if (x + 1 > right) right = x + 1;
                if (y < top) top = y;
                bottom = y + 1;
            }
            if (mode & (hit ? 8 : 4)) {
                const uint32_t color = hit ? changed : same;
                for (unsigned channel = 0; channel < 4; ++channel) {
                    target[channel] = (uint8_t)(color >> (channel * 8));
                }
            }
        }
    }
    if (mode == 1 && count) {
        bounds[0] = left;
        bounds[1] = top;
        bounds[2] = right - left;
        bounds[3] = bottom - top;
    }
    return count;
}


void rpkrkr_pixels_fast_shrink(uint8_t *output, const uint8_t *source, uint32_t sw, uint32_t sh,
                               uint32_t dw, uint32_t dh, uint32_t step_x, uint32_t step_y)
{
    for (uint32_t y = 0; y < dh; ++y) {
        const uint32_t top = y * step_y;
        const uint32_t count_y = step_y < sh - top ? step_y : sh - top;
        for (uint32_t x = 0; x < dw; ++x, output += 4) {
            const uint32_t left = x * step_x;
            const uint32_t count_x = step_x < sw - left ? step_x : sw - left;
            uint64_t totals[3] = {0, 0, 0};
            for (uint32_t row = 0; row < count_y; ++row) {
                const uint8_t *sample = source + ((top + row) * (size_t)sw + left) * 4;
                uint64_t sums[3] = {0, 0, 0};
                for (uint32_t col = 0; col < count_x; ++col, sample += 4) {
                    for (unsigned channel = 0; channel < 3; ++channel) {
                        sums[channel] += sample[channel];
                    }
                }
                for (unsigned channel = 0; channel < 3; ++channel) {
                    totals[channel] += sums[channel] / count_x;
                }
            }
            for (unsigned channel = 0; channel < 3; ++channel) {
                output[channel] = (uint8_t)(totals[channel] / count_y);
            }
            output[3] = 255;
        }
    }
}


void rpkrkr_pixels_lightness_rgb(uint8_t *dst, size_t dst_stride, size_t width, size_t height,
                                 const uint8_t palette[3 * 256], int weight)
{
    if (weight <= 0 || weight > 256)
        return;
    const unsigned base = (unsigned)(256 - weight);
    for (size_t y = 0; y < height; ++y) {
        uint8_t *pixel = dst + y * dst_stride;
        for (size_t x = 0; x < width; ++x, pixel += 4) {
            const unsigned r = pixel[0], g = pixel[1], b = pixel[2];
            unsigned lo = r < g ? r : g;
            unsigned hi = r > g ? r : g;
            lo = b < lo ? b : lo;
            hi = b > hi ? b : hi;
            const uint8_t *rgb = palette + 3 * ((lo + hi + 1) >> 1);
            for (unsigned channel = 0; channel < 3; ++channel)
                pixel[channel] = (uint8_t)(((unsigned)rgb[channel] * (unsigned)weight
                    + (unsigned)pixel[channel] * base) >> 8);
        }
    }
}


static int64_t aa_max(int64_t a, int64_t b)
{
    return a > b ? a : b;
}

static int64_t aa_min(int64_t a, int64_t b)
{
    return a < b ? a : b;
}

static int64_t aa_signed32(uint32_t value)
{
    return value <= INT32_MAX ? (int64_t)value : (int64_t)value - INT64_C(4294967296);
}

static uint8_t aa_average(uint32_t sum, uint32_t area)
{
    return (uint8_t)(aa_signed32(sum) / aa_signed32(area));
}

int rpkrkr_pixels_stretch_copy_aa(uint8_t *dst, const uint8_t *src, int32_t dst_width,
    int32_t dst_height, int32_t src_width, int32_t src_height, int32_t dx, int32_t dy,
    int32_t dw, int32_t dh, int32_t sx, int32_t sy, int32_t sw, int32_t sh)
{
    if (!dst || !src || dst == src || dst_width <= 0 || dst_height <= 0 || src_width <= 0
        || src_height <= 0 || (uint64_t)dst_width * dst_height > 16777216u
        || (uint64_t)src_width * src_height > 16777216u
        || dx < 0 || dy < 0 || sx < 0 || sy < 0 || dw <= 0 || dh <= 0 || sw <= 0 || sh <= 0
        || (int64_t)dx + dw > dst_width || (int64_t)dy + dh > dst_height
        || (int64_t)sx + sw > src_width || (int64_t)sy + sh > src_height) {
        return 0;
    }
    const int64_t fixed = INT64_C(4096);
    const int64_t ratio_x = sw * fixed / dw, ratio_y = sh * fixed / dh;
    const size_t src_stride = (size_t)src_width * 4;
    const size_t dst_stride = (size_t)dst_width * 4;
    for (int32_t row = 0; row < dh; row++) {
        const int64_t top = sy * fixed + row * ratio_y, bottom = top + ratio_y;
        const int64_t source_top = top >> 12;
        /* The complete source image's last row and column are excluded. */
        const int64_t source_bottom = aa_min((bottom + fixed - 1) >> 12, src_height - 1);
        uint8_t *out = dst + (size_t)(dy + row) * dst_stride + (size_t)dx * 4;
        for (int32_t col = 0; col < dw; col++, out += 4) {
            const int64_t left = sx * fixed + col * ratio_x, right = left + ratio_x;
            const int64_t source_left = left >> 12;
            const int64_t source_right = aa_min((right + fixed - 1) >> 12, src_width - 1);
            /* Unsigned wrap reproduces the legacy signed 32-bit accumulators.
             * Each division reinterprets both operands as signed and rounds toward zero. */
            uint32_t alpha_sum = 0, red_sum = 0, green_sum = 0, blue_sum = 0;
            uint32_t alpha_area = 0, rgb_area = 0;
            for (int64_t y = source_top; y < source_bottom; y++) {
                const int64_t height = aa_min(bottom, (y + 1) * fixed) - aa_max(top, y * fixed);
                if (height <= 0) {
                    continue;
                }
                const uint8_t *in = src + (size_t)y * src_stride + (size_t)source_left * 4;
                for (int64_t x = source_left; x < source_right; x++, in += 4) {
                    const int64_t width = aa_min(right, (x + 1) * fixed) - aa_max(left, x * fixed);
                    const uint32_t area = (uint32_t)((width * height) >> 12);
                    const uint32_t alpha = in[3];
                    const uint32_t color_area = area * alpha >> 8;
                    alpha_area += area;
                    alpha_sum += alpha * area;
                    rgb_area += color_area;
                    red_sum += in[0] * color_area;
                    green_sum += in[1] * color_area;
                    blue_sum += in[2] * color_area;
                }
            }
            if (alpha_area) {
                out[0] = rgb_area ? aa_average(red_sum, rgb_area) : 0;
                out[1] = rgb_area ? aa_average(green_sum, rgb_area) : 0;
                out[2] = rgb_area ? aa_average(blue_sum, rgb_area) : 0;
                out[3] = aa_average(alpha_sum, alpha_area);
            }
        }
    }
    return 1;
}


static inline int64_t perspective_floor_div(int64_t a, int64_t b)
{
    return a / b - (a % b < 0);
}


static inline int64_t perspective_read_coordinate(const uint8_t *raw)
{
    const uint32_t word = load_rgba(raw);
    return word <= INT32_MAX ? word : (int64_t)word - (INT64_C(1) << 32);
}


typedef struct {
    int64_t position;
    int64_t increment;
    int remainder;
    int error;
} PerspectiveAxis;


static PerspectiveAxis perspective_axis(const uint8_t *first, const uint8_t *last, int steps)
{
    const int64_t begin = perspective_read_coordinate(first);
    const int64_t delta = perspective_read_coordinate(last) - begin - 1;
    const int64_t quotient = perspective_floor_div(delta, steps);
    return (PerspectiveAxis){begin, quotient, (int)(delta - quotient * steps + 1), -1};
}


static inline int64_t perspective_axis_next(PerspectiveAxis *axis, int steps)
{
    axis->error += axis->remainder;
    if (axis->error >= steps) {
        axis->error -= steps;
        ++axis->position;
    }
    const int64_t position = axis->position;
    axis->position += axis->increment;
    return position;
}


static inline unsigned perspective_hermite(unsigned f)
{
    // Exact integer form of round((f/256)^2 * (3 - 2*f/256) * 16384).
    return (f * f * (768 - 2 * f) + 512) >> 10;
}


static void perspective_pixel(uint8_t *target, const uint8_t *source, uint32_t width, uint32_t height,
                              int64_t x, int64_t y, unsigned cover)
{
    x -= 128;
    y -= 128;
    const int64_t ix = perspective_floor_div(x, 256), iy = perspective_floor_div(y, 256);
    if (ix < -1 || iy < -1 || ix >= width || iy >= height) return;
    const unsigned fx = (unsigned)(x - 256 * ix), fy = (unsigned)(y - 256 * iy);
    unsigned color[4] = {8192, 8192, 8192, 8192};
    if (!(fx || fy)) {
        if (ix < 0 || iy < 0) return;
        const uint8_t *sample = source + ((size_t)iy * width + (size_t)ix) * 4;
        for (size_t c = 0; c < 4; ++c) color[c] = (unsigned)sample[c] << 14;
    } else {
        const unsigned wx = perspective_hermite(fx), wy = perspective_hermite(fy);
        const unsigned horizontal[] = {16384 - wx, wx}, vertical[] = {16384 - wy, wy};
        for (int j = 0; j < 2; ++j) {
            const int64_t sy = iy + j;
            if (sy < 0 || sy >= height) continue;
            for (int i = 0; i < 2; ++i) {
                const int64_t sx = ix + i;
                if (sx < 0 || sx >= width) continue;
                const uint8_t *sample = source + ((size_t)sy * width + (size_t)sx) * 4;
                const unsigned weight = (horizontal[i] * vertical[j] + 8192) >> 14;
                for (size_t c = 0; c < 4; ++c) color[c] += sample[c] * weight;
            }
        }
    }
    const unsigned alpha = min_byte(color[3] >> 14);
    if (!alpha) return;
    const unsigned opacity = alpha * (cover + 1) >> 8;
    const unsigned inverse = 255 - opacity;
    for (size_t c = 0; c < 3; ++c) {
        const unsigned sample = (color[c] >> 14) < alpha ? color[c] >> 14 : alpha;
        target[c] = opacity == 255 ? (uint8_t)sample :
            min_byte((target[c] * inverse + sample * (cover + 1)) >> 8);
    }
    target[3] = 255 - (inverse * (255 - target[3]) >> 8);
}


int rpkrkr_pixels_perspective_spans(uint8_t *target, const uint8_t *source,
                                   uint32_t width, uint32_t height, uint32_t sw, uint32_t sh,
                                   const uint8_t *segments, size_t length)
{
    enum { SEGMENT_BYTES = 40 };
    const uint64_t count = (uint64_t)width * height, samples = (uint64_t)sw * sh;
    if (!count || !samples || count > 16777216 || samples > 16777216 ||
        !length || length % SEGMENT_BYTES) return 0;
    // Check the complete command buffer before changing the destination.
    for (size_t i = 0; i < length; i += SEGMENT_BYTES) {
        const uint8_t *record = segments + i;
        const uint32_t index = load_rgba(record);
        const unsigned pixels = record[20], steps = record[21];
        if (index >= count || !pixels || pixels > steps || steps > 16 ||
            pixels > width - index % width) return 0;
    }
    for (size_t i = 0; i < length; i += SEGMENT_BYTES) {
        const uint8_t *record = segments + i;
        uint8_t *out = target + (size_t)load_rgba(record) * 4;
        const unsigned pixels = record[20], steps = record[21];
        PerspectiveAxis x = perspective_axis(record + 4, record + 12, steps);
        PerspectiveAxis y = perspective_axis(record + 8, record + 16, steps);
        for (unsigned j = 0; j < pixels; ++j, out += 4) {
            const int64_t sx = perspective_axis_next(&x, steps);
            const int64_t sy = perspective_axis_next(&y, steps);
            if (record[24 + j]) perspective_pixel(out, source, sw, sh, sx, sy, record[24 + j]);
        }
    }
    return 1;
}


/* The maps hold (total, start) per output, a final end offset, then
 * (source_position, alpha_weight, rgb_weight) for each tap. */
static const uint32_t *shrink_map(const uint32_t *data, size_t words, uint32_t outputs, uint32_t source_size)
{
    const size_t header = (size_t)outputs * 2 + 1;
    if (!data || words < header || (words - header) % 3
        || data[1] != 0 || data[header - 1] != (words - header) / 3) {
        return NULL;
    }
    uint32_t previous = 0;
    for (size_t offset = 3; offset < header - 1; offset += 2) {
        if (data[offset] < previous || data[offset] > data[header - 1]) {
            return NULL;
        }
        previous = data[offset];
    }
    const uint32_t *entries = data + header;
    for (size_t offset = 0; offset < words - header; offset += 3) {
        if (entries[offset] >= source_size) {
            return NULL;
        }
    }
    return entries;
}

static uint32_t shrink_map_end(const uint32_t *data, uint32_t outputs, uint32_t index)
{
    return data[index + 1 == outputs ? (size_t)outputs * 2 : (size_t)index * 2 + 3];
}

int rpkrkr_pixels_shrink_copy(uint8_t *dst, const uint8_t *src, uint32_t dst_width,
    uint32_t dst_height, uint32_t src_width, uint32_t src_height, uint32_t dx, uint32_t dy,
    uint32_t dw, uint32_t dh, const uint32_t *x_map, size_t x_words, const uint32_t *y_map, size_t y_words)
{
    if (!dst || !src || dst == src || !dst_width || !dst_height || !src_width || !src_height
        || !dw || !dh || (uint64_t)dst_width * dst_height > 16777216u
        || (uint64_t)src_width * src_height > 16777216u
        || (uint64_t)dx + dw > dst_width || (uint64_t)dy + dh > dst_height) {
        return 0;
    }
    const uint32_t *x_entries = shrink_map(x_map, x_words, dw, src_width);
    const uint32_t *y_entries = shrink_map(y_map, y_words, dh, src_height);
    if (!x_entries || !y_entries) {
        return 0;
    }
    const size_t src_stride = (size_t)src_width * 4;
    const size_t dst_stride = (size_t)dst_width * 4;
    for (uint32_t row = 0; row < dh; row++) {
        const uint32_t v_total = y_map[(size_t)row * 2];
        const uint32_t y_start = y_map[(size_t)row * 2 + 1], y_end = shrink_map_end(y_map, dh, row);
        uint8_t *out = dst + (size_t)(dy + row) * dst_stride + (size_t)dx * 4;
        for (uint32_t col = 0; col < dw; col++, out += 4) {
            const uint32_t divisor = x_map[(size_t)col * 2] * v_total;
            if (!divisor) {
                continue;
            }
            const uint32_t x_start = x_map[(size_t)col * 2 + 1], x_end = shrink_map_end(x_map, dw, col);
            uint32_t red = 0, green = 0, blue = 0, alpha = 0;
            for (uint32_t y = y_start; y < y_end; y++) {
                const uint32_t *v = y_entries + (size_t)y * 3;
                const uint8_t *source_row = src + (size_t)v[0] * src_stride;
                for (uint32_t x = x_start; x < x_end; x++) {
                    const uint32_t *h = x_entries + (size_t)x * 3;
                    const uint8_t *sample = source_row + (size_t)h[0] * 4;
                    const uint32_t color_weight = h[2] * v[2];
                    red += sample[0] * color_weight;
                    green += sample[1] * color_weight;
                    blue += sample[2] * color_weight;
                    alpha += sample[3] * h[1] * v[1];
                }
            }
            /* Every multiplication and accumulation deliberately wraps modulo 2^32.
             * The original divides unsigned numerators by the full pixel area once. */
            out[0] = (uint8_t)(red / divisor);
            out[1] = (uint8_t)(green / divisor);
            out[2] = (uint8_t)(blue / divisor);
            out[3] = (uint8_t)(alpha / divisor);
        }
    }
    return 1;
}


static inline double modulate_hue_value(double low, double high, double hue)
{
    // All callers bound hue before it reaches this kernel. Subtracting its
    // integer part is exact, then match Python's positive divisor remainder.
    hue -= (int32_t)hue;
    if (hue < 0) hue += 1.0;
    if (hue < 1.0 / 6.0) return low + (high - low) * hue * 6.0;
    if (hue < 0.5) return high;
    if (hue < 2.0 / 3.0) return low + (high - low) * (2.0 / 3.0 - hue) * 6.0;
    return low;
}


int rpkrkr_pixels_modulate_rgba(uint8_t *target, size_t count, double hue, double saturation, double lightness)
{
    if (!(hue >= -8.0 && hue <= 8.0 && saturation >= -1.0 && saturation <= 1.0 &&
          lightness >= -1.0 && lightness <= 1.0)) return 0;
    for (size_t i = 0; i < count; ++i, target += 4) {
        const double red = target[0] / 255.0, green = target[1] / 255.0, blue = target[2] / 255.0;
        const double max_rg = red > green ? red : green, min_rg = red < green ? red : green;
        const double maximum = max_rg > blue ? max_rg : blue, minimum = min_rg < blue ? min_rg : blue;
        const double delta = maximum - minimum, total = maximum + minimum;
        double l = total / 2.0, s = 0.0, h = hue;
        if (delta) {
            s = delta / (l < 0.5 ? total : 2.0 - total);
            const double sector = maximum == red ? (green - blue) / delta :
                maximum == green ? 2.0 + (blue - red) / delta : 4.0 + (red - green) / delta;
            h += sector / 6.0;
        }
        s += (saturation > 0 ? 1.0 - s : s) * saturation;
        l += (lightness > 0 ? 1.0 - l : l) * lightness;
        if (!s) {
            target[0] = target[1] = target[2] = (uint8_t)(int32_t)(l * 255.0);
            continue;
        }
        const double high = l <= 0.5 ? l * (1.0 + s) : l + s - l * s;
        const double low = 2.0 * l - high;
        target[0] = (uint8_t)(int32_t)(255.0 * modulate_hue_value(low, high, h + 1.0 / 3.0));
        target[1] = (uint8_t)(int32_t)(255.0 * modulate_hue_value(low, high, h));
        target[2] = (uint8_t)(int32_t)(255.0 * modulate_hue_value(low, high, h - 1.0 / 3.0));
    }
    return 1;
}


static unsigned ooze_neighbors(uint32_t index, uint32_t width, uint32_t height, uint32_t side[4])
{
    unsigned count = 0;
    uint32_t col = index % width;
    if (col) {
        side[count++] = index - 1;
    }
    if (col + 1 < width) {
        side[count++] = index + 1;
    }
    if (index >= width) {
        side[count++] = index - width;
    }
    if (index / width + 1 < height) {
        side[count++] = index + width;
    }
    return count;
}

int rpkrkr_pixels_ooze_color(uint8_t *data, uint32_t width, uint32_t height, uint32_t levels)
{
    if (!data || !width || !height || !levels || (uint64_t)width * height > (32u * 1024 * 1024) / 5) {
        return 0;
    }
    const uint32_t size = width * height;
    uint32_t *queue = calloc(size, sizeof(uint32_t) + sizeof(uint8_t));
    if (!queue) {
        return 0;
    }
    uint8_t *state = (uint8_t *)(queue + size);
    for (uint32_t i = 0; i < size; i++) {
        uint8_t *pixel = data + (size_t)i * 4;
        state[i] = pixel[3] != 0;
        if (!state[i]) {
            pixel[0] = pixel[1] = pixel[2] = 0;
        }
    }
    uint32_t head = 0, tail = 0;
    for (uint32_t i = 0; i < size; i++) {
        if (state[i]) {
            continue;
        }
        uint32_t side[4];
        unsigned count = ooze_neighbors(i, width, height, side);
        for (unsigned j = 0; j < count; j++) {
            if (state[side[j]] == 1) {
                state[i] = 2;
                queue[tail++] = i;
                break;
            }
        }
    }
    while (levels && head < tail) {
        levels--;
        const uint32_t end = tail;
        /* Queued pixels become eligible as sources only after the entire round. */
        for (uint32_t i = head; i < end; i++) {
            uint32_t index = queue[i], side[4];
            unsigned count = ooze_neighbors(index, width, height, side);
            unsigned red = 0, green = 0, blue = 0, samples = 0;
            for (unsigned j = 0; j < count; j++) {
                if (state[side[j]] == 1) {
                    const uint8_t *neighbor = data + (size_t)side[j] * 4;
                    red += neighbor[0];
                    green += neighbor[1];
                    blue += neighbor[2];
                    samples++;
                }
            }
            uint8_t *pixel = data + (size_t)index * 4;
            pixel[0] = (uint8_t)(red / samples);
            pixel[1] = (uint8_t)(green / samples);
            pixel[2] = (uint8_t)(blue / samples);
        }
        for (; head < end; head++) {
            uint32_t index = queue[head], side[4];
            unsigned count = ooze_neighbors(index, width, height, side);
            state[index] = 1;
            if (levels) {
                for (unsigned j = 0; j < count; j++) {
                    if (!state[side[j]]) {
                        state[side[j]] = 2;
                        queue[tail++] = side[j];
                    }
                }
            }
        }
    }
    free(queue);
    return 1;
}

static uint8_t btoa_scale(uint8_t value, unsigned alpha)
{
    unsigned product = value * alpha;
    return (uint8_t)((product + (product >> 7)) >> 8);
}

int rpkrkr_pixels_btoa_rect(uint8_t *dst, size_t dst_stride, const uint8_t *src, size_t src_stride,
                             size_t width, size_t height, unsigned mode, unsigned threshold)
{
    if (!dst || !src || dst == src || !width || !height || mode > 2 || threshold > 255
        || width > dst_stride / 4 || width > src_stride / 4) {
        return 0;
    }
    for (size_t y = 0; y < height; y++) {
        uint8_t *to = dst + y * dst_stride;
        const uint8_t *from = src + y * src_stride;
        for (size_t x = 0; x < width; x++, to += 4, from += 4) {
            unsigned alpha = from[3];
            if (mode == 0) {
                to[3] = btoa_scale(to[3], alpha);
            } else if (mode == 1) {
                for (unsigned c = 0; c < 4; c++) {
                    to[c] = btoa_scale(to[c], alpha);
                }
            } else if (alpha >= threshold) {
                memcpy(to, from, 4);
            }
        }
    }
    return 1;
}


void rpkrkr_pixels_grayscale(uint8_t *dst, size_t dst_stride, size_t width, size_t height)
{
    for (size_t y = 0; y < height; y++) {
        uint8_t *pixel = dst + y * dst_stride;
        for (size_t x = 0; x < width; x++, pixel += 4) {
            uint8_t gray = (54 * pixel[0] + 183 * pixel[1] + 19 * pixel[2]) >> 8;
            pixel[0] = pixel[1] = pixel[2] = gray;
        }
    }
}


void rpkrkr_pixels_convert_alpha(uint8_t *dst, size_t dst_stride,
                                 size_t width, size_t height, int additive)
{
    for (size_t y = 0; y < height; y++) {
        uint8_t *pixel = dst + y * dst_stride;
        if (additive) {
            for (size_t x = 0; x < width; x++, pixel += 4) {
                unsigned alpha = pixel[3];
                for (size_t channel = 0; channel < 3; channel++) {
                    pixel[channel] = (uint8_t)(pixel[channel] * alpha >> 8);
                }
            }
        } else {
            for (size_t x = 0; x < width; x++, pixel += 4) {
                unsigned alpha = pixel[3];
                if (alpha == 255) {
                    continue;
                }
                for (size_t channel = 0; channel < 3; channel++) {
                    pixel[channel] = alpha ? min_byte(pixel[channel] * 255 / alpha) : 0;
                }
            }
        }
    }
}


void rpkrkr_pixels_straight_alpha_for_blit(uint8_t *dst, size_t dst_stride, size_t width, size_t height)
{
    for (size_t y = 0; y < height; y++) {
        uint8_t *pixel = dst + y * dst_stride;
        for (size_t x = 0; x < width; x++, pixel += 4) {
            unsigned alpha = pixel[3];
            if (alpha == 0 || alpha == 255 || !(pixel[0] | pixel[1] | pixel[2])) {
                continue;
            }
            for (size_t channel = 0; channel < 3; channel++) {
                unsigned value = pixel[channel];
                pixel[channel] = value >= alpha ? 255 : (uint8_t)((value * 255 + alpha / 2) / alpha);
            }
        }
    }
}


void rpkrkr_pixels_flip_horizontal(uint8_t *dst, size_t dst_stride, size_t width, size_t height)
{
    for (size_t y = 0; y < height; y++) {
        uint8_t *row = dst + y * dst_stride;
        for (size_t x = 0; x < width / 2; x++) {
            uint8_t *left = row + x * 4;
            uint8_t *right = row + (width - x - 1) * 4;
            uint8_t pixel[4];
            memcpy(pixel, left, 4);
            memcpy(left, right, 4);
            memcpy(right, pixel, 4);
        }
    }
}


void rpkrkr_pixels_gamma(uint8_t *dst, size_t dst_stride, size_t width, size_t height,
                          const uint8_t tables[3 * 256], int additive)
{
    for (size_t y = 0; y < height; y++) {
        uint8_t *pixel = dst + y * dst_stride;
        for (size_t x = 0; x < width; x++, pixel += 4) {
            unsigned alpha = pixel[3];
            if (!alpha) {
                continue;
            }
            if (!additive || alpha == 255) {
                for (size_t channel = 0; channel < 3; channel++) {
                    pixel[channel] = tables[channel * 256 + pixel[channel]];
                }
                continue;
            }
            unsigned alpha_weight = alpha + (alpha >> 7);
            unsigned reciprocal = 65536 / alpha;
            if (reciprocal > 32767) {
                reciprocal = 32767;
            }
            for (size_t channel = 0; channel < 3; channel++) {
                unsigned color = pixel[channel];
                unsigned straight = min_byte(reciprocal * color >> 8);
                unsigned extra = color > alpha ? color - alpha : 0;
                unsigned corrected = tables[channel * 256 + straight];
                pixel[channel] = min_byte((corrected * alpha_weight >> 8) + extra);
            }
        }
    }
}


void rpkrkr_pixels_fill(uint8_t *dst, size_t dst_stride, size_t width, size_t height,
                         uint32_t color, int face, int opacity)
{
    if (!opacity) {
        return;
    }
    unsigned rgb[3] = {(color >> 16) & 255, (color >> 8) & 255, color & 255};
    unsigned amount = opacity > 0 ? (unsigned)opacity : 0;
    unsigned remaining = 255 - amount;
    if (face == 4) {
        for (size_t channel = 0; channel < 3; channel++) {
            rgb[channel] = rounded_alpha_scale(rgb[channel], amount);
        }
    }

    for (size_t y = 0; y < height; y++) {
        uint8_t *pixel = dst + y * dst_stride;
        for (size_t x = 0; x < width; x++, pixel += 4) {
            unsigned coverage = pixel[3];
            if (amount == 255) {
                pixel[0] = rgb[0];
                pixel[1] = rgb[1];
                pixel[2] = rgb[2];
                if (face != 1) {
                    pixel[3] = 255;
                }
            } else if (face == 1) {
                for (size_t channel = 0; channel < 3; channel++) {
                    pixel[channel] = (rgb[channel] * amount + pixel[channel] * remaining) >> 8;
                }
            } else if (face == 4) {
                for (size_t channel = 0; channel < 3; channel++) {
                    pixel[channel] = min_byte(rgb[channel] + rounded_alpha_scale(pixel[channel], remaining));
                }
                pixel[3] = amount + rounded_alpha_scale(coverage, remaining);
            } else if (amount) {
                unsigned combined = amount * 255 + coverage * remaining;
                unsigned weight = amount * 65025 / combined;
                for (size_t channel = 0; channel < 3; channel++) {
                    pixel[channel] = lerp_256(rgb[channel], pixel[channel], weight);
                }
                pixel[3] = 255 - remaining * (255 - coverage) / 255;
            } else {
                pixel[3] = coverage * (unsigned)(255 + opacity) >> 8;
            }
        }
    }
}


void rpkrkr_pixels_nearest(uint8_t *dst, size_t dst_stride, const uint8_t *src,
                           const size_t *src_x, const size_t *src_y, size_t width, size_t height,
                           int operation, int opacity)
{
    for (size_t y = 0; y < height; y++) {
        if (src_y[y] == SIZE_MAX) {
            continue;
        }
        uint8_t *dest = dst + y * dst_stride;
        const uint8_t *source = src + src_y[y];

        for (size_t x = 0; x < width; x++) {
            if (src_x[x] == SIZE_MAX) {
                continue;
            }
            uint8_t *d = dest + x * 4;
            const uint8_t *s = source + src_x[x];
            switch (operation) {
            case 0:
                memcpy(d, s, 4);
                break;
            case 1:
                memcpy(d, s, 3);
                d[3] = 255;
                break;
            case 2:
                alpha_pixel(d, s, (unsigned)opacity);
                break;
            default:
                rgb_pixel(d, s, operation, (unsigned)opacity, 0);
                break;
            }
        }
    }
}


static inline size_t window_start(size_t center, size_t radius)
{
    return center > radius ? center - radius : 0;
}


static inline size_t window_end(size_t center, size_t radius, size_t length)
{
    return radius < length - center - 1 ? center + radius + 1 : length;
}


static void blur_accumulate_row(int64_t (*columns)[4], const uint8_t *row, size_t count,
                               int weighted, int direction)
{
    for (size_t x = 0; x < count; x++, row += 4) {
        unsigned alpha = row[3];
        unsigned coverage = weighted ? alpha + (alpha >> 7) : 256;
        for (size_t channel = 0; channel < 3; channel++) {
            columns[x][channel] += direction * (int)(row[channel] * coverage >> 8);
        }
        columns[x][3] += direction * (int)alpha;
    }
}


static void blur_output_row(uint8_t *dest, int64_t (*columns)[4], size_t column_base,
                            size_t width, size_t left, size_t right, size_t radius,
                            size_t rows, int weighted, int fixed_point)
{
    size_t first = column_base;
    size_t last = window_end(left, radius, width);
    int64_t totals[4] = {0, 0, 0, 0};

    for (size_t col = first; col < last; col++) {
        for (size_t channel = 0; channel < 4; channel++) {
            totals[channel] += columns[col - column_base][channel];
        }
    }

    for (size_t x = left; x < right; x++, dest += 4) {
        int64_t count = (int64_t)((last - first) * rows);
        int64_t bias = count / 2;
        if (fixed_point) {
            int64_t reciprocal = 65536 / count;
            for (size_t channel = 0; channel < 4; channel++) {
                dest[channel] = ((totals[channel] + bias) * reciprocal) >> 16;
            }
        } else {
            /* The larger kernel's rounded reciprocal gives the exact quotient. */
            for (size_t channel = 0; channel < 4; channel++) {
                dest[channel] = (totals[channel] + bias) / count;
            }
        }

        if (weighted && dest[3] != 255) {
            for (size_t channel = 0; channel < 3; channel++) {
                dest[channel] = dest[3] ? min_byte(dest[channel] * 255u / dest[3]) : 0;
            }
        }

        if (x + 1 == right) {
            break;
        }
        if (x >= radius) {
            for (size_t channel = 0; channel < 4; channel++) {
                totals[channel] -= columns[first - column_base][channel];
            }
            first++;
        }
        if (last < width) {
            for (size_t channel = 0; channel < 4; channel++) {
                totals[channel] += columns[last - column_base][channel];
            }
            last++;
        }
    }
}


static int box_blur(uint8_t *dst, const uint8_t *src, size_t width, size_t height,
                    size_t left, size_t top, size_t right, size_t bottom,
                    size_t radius_x, size_t radius_y, int weighted, int fixed_point,
                    int64_t (*columns)[4], size_t scratch_columns)
{
    if (left >= right || top >= bottom || right > width || bottom > height ||
        width > SIZE_MAX / 4 / height || width > INT64_MAX / 256 / height) {
        return 0;
    }
    size_t first_column = window_start(left, radius_x);
    size_t coverage = window_end(right - 1, radius_x, width) - first_column;
    if (coverage > SIZE_MAX / sizeof(*columns)) {
        return 0;
    }
    int owned = columns == NULL;
    if (owned) {
        columns = calloc(coverage, sizeof(*columns));
        if (!columns) {
            return 0;
        }
    } else {
        if (scratch_columns < coverage) {
            return 0;
        }
        memset(columns, 0, coverage * sizeof(*columns));
    }

    size_t stride = width * 4;
    size_t first = window_start(top, radius_y);
    size_t last = window_end(top, radius_y, height);
    for (size_t row = first; row < last; row++) {
        blur_accumulate_row(columns, src + row * stride + first_column * 4, coverage, weighted, 1);
    }
    for (size_t y = top; y < bottom; y++) {
        blur_output_row(dst + y * stride + left * 4, columns, first_column, width,
                        left, right, radius_x, last - first, weighted, fixed_point);
        if (y + 1 == bottom) {
            break;
        }
        if (y >= radius_y) {
            blur_accumulate_row(columns, src + first * stride + first_column * 4, coverage, weighted, -1);
            first++;
        }
        if (last < height) {
            blur_accumulate_row(columns, src + last * stride + first_column * 4, coverage, weighted, 1);
            last++;
        }
    }
    if (owned) {
        free(columns);
    }
    return 1;
}

int rpkrkr_pixels_box_blur(uint8_t *dst, const uint8_t *src, size_t width, size_t height,
                          size_t left, size_t top, size_t right, size_t bottom,
                          size_t radius_x, size_t radius_y, int weighted, int fixed_point)
{
    return box_blur(dst, src, width, height, left, top, right, bottom, radius_x, radius_y,
                    weighted, fixed_point, NULL, 0);
}

int rpkrkr_pixels_box_blur_workspace(
    uint8_t *dst, const uint8_t *src, size_t width, size_t height,
    size_t left, size_t top, size_t right, size_t bottom,
    size_t radius_x, size_t radius_y, int weighted, int fixed_point,
    int64_t *scratch, size_t scratch_columns)
{
    return scratch != NULL && box_blur(dst, src, width, height, left, top, right, bottom,
                                       radius_x, radius_y, weighted, fixed_point,
                                       (int64_t (*)[4])scratch, scratch_columns);
}


typedef struct {
    size_t first, second;
    double fraction;
} BilinearTap;


/* Match Python's separately rounded products and additions. */
#if defined(__GNUC__) && !defined(__clang__)
#pragma GCC push_options
#pragma GCC optimize ("fp-contract=off")
#endif
static inline BilinearTap bilinear_tap(size_t point, int32_t origin, size_t length,
                                       size_t output, size_t extent, size_t stride)
{
#if defined(__clang__)
#pragma clang fp contract(off)
#endif
    size_t minimum = origin > 0 ? (size_t)origin : 0;
    size_t maximum = minimum + extent - 1;
    double position = origin + ((double)point + 0.5) * (double)length / (double)output - 0.5;
    if (position < (double)minimum) {
        position = (double)minimum;
    } else if (position > (double)maximum) {
        position = (double)maximum;
    }
    size_t first = (size_t)position;
    size_t second = first < maximum ? first + 1 : first;
    BilinearTap tap = {(first - minimum) * stride, (second - minimum) * stride,
                       position - (double)first};
    return tap;
}


static inline double weighted_channel_sum(const uint8_t *const samples[4], const double weights[4],
                                           size_t count, size_t channel, int compensated)
{
#if defined(__clang__)
#pragma clang fp contract(off)
#endif
    double total = samples[0][channel] * weights[0];
    if (!compensated) {
        for (size_t i = 1; i < count; i++) {
            total += samples[i][channel] * weights[i];
        }
        return total;
    }
    /* CPython's compensated sum. All four terms are finite and nonnegative. */
    double correction = 0.0;
    for (size_t i = 1; i < count; i++) {
        double value = samples[i][channel] * weights[i];
        double next = total + value;
        correction += total >= value ? (total - next) + value : (value - next) + total;
        total = next;
    }
    return total + correction;
}


static inline uint8_t draw_bitmap_round(double value)
{
    uint32_t whole = (uint32_t)value;
    double fraction = value - whole;
    return (uint8_t)(whole + (fraction > 0.5 || (fraction == 0.5 && (whole & 1))));
}

/* LayerExDraw's portable sampler, using the already inverted matrix and
 * fractional source rectangle. Coordinates and interpolation terms retain the
 * order of Python's float expressions. No source or destination plane aliases. */
int rpkrkr_pixels_draw_bitmap_rgba(uint8_t *dst, const uint8_t *src,
    uint32_t width, uint32_t height, uint32_t sw, uint32_t sh,
    uint32_t left, uint32_t top, uint32_t right, uint32_t bottom,
    const double options[10], uint32_t sum_mode)
{
#if defined(__clang__)
#pragma clang fp contract(off)
#endif
    if (!dst || !src || dst == src || !options || sum_mode != 1 || !sw || !sh
        || (uint64_t)width * height > 16777216u || (uint64_t)sw * sh > 16777216u
        || left >= right || top >= bottom || right > width || bottom > height) {
        return 0;
    }
    for (size_t i = 0; i < 10; i++) {
        /* Bound finite products even for the largest supported image. */
        if (!(options[i] >= -0x1p512 && options[i] <= 0x1p512)) {
            return 0;
        }
    }
    const double a = options[0], b = options[1], c = options[2], d = options[3];
    const double tx = options[4], ty = options[5], sx = options[6], sy = options[7];
    const double region_w = options[8], region_h = options[9];
    if (region_w <= 0 || region_h <= 0) {
        return 0;
    }
    for (uint32_t j = top; j < bottom; j++) {
        const double center_y = (double)j + 0.5;
        const double cy = c * center_y, dy = d * center_y;
        uint8_t *dest = dst + ((size_t)j * width + left) * 4;
        for (uint32_t i = left; i < right; i++, dest += 4) {
            const double center_x = (double)i + 0.5;
            const double x = a * center_x + cy + tx, y = b * center_x + dy + ty;
            const double source_x = x + sx, source_y = y + sy;
            if (!(x >= 0 && x < region_w && y >= 0 && y < region_h
                    && source_x >= 0 && source_x < sw && source_y >= 0 && source_y < sh)) {
                continue;
            }
            const double u = source_x - 0.5, v = source_y - 0.5;
            const int32_t first_x = u < 0 ? -1 : (int32_t)u;
            const int32_t first_y = v < 0 ? -1 : (int32_t)v;
            const double fx = u - first_x, fy = v - first_y;
            const uint32_t x0 = first_x < 0 ? 0 : (uint32_t)first_x;
            const uint32_t y0 = first_y < 0 ? 0 : (uint32_t)first_y;
            const uint32_t x1 = (uint32_t)(first_x + 1) < sw ? (uint32_t)(first_x + 1) : sw - 1;
            const uint32_t y1 = (uint32_t)(first_y + 1) < sh ? (uint32_t)(first_y + 1) : sh - 1;
            const uint8_t *samples[4] = {
                src + ((size_t)y0 * sw + x0) * 4, src + ((size_t)y0 * sw + x1) * 4,
                src + ((size_t)y1 * sw + x0) * 4, src + ((size_t)y1 * sw + x1) * 4,
            };
            double weights[4] = {(1 - fx) * (1 - fy), fx * (1 - fy), (1 - fx) * fy, fx * fy};
            const double alpha = weighted_channel_sum(samples, weights, 4, 3, 1);
            const uint8_t opacity = draw_bitmap_round(alpha);
            if (!opacity) {
                continue;
            }
            for (size_t tap = 0; tap < 4; tap++) {
                weights[tap] *= samples[tap][3];
            }
            uint8_t rgb[3];
            for (size_t channel = 0; channel < 3; channel++) {
                rgb[channel] = draw_bitmap_round(weighted_channel_sum(samples, weights, 4, channel, 1) / alpha);
            }
            /* straight_over clears hidden RGB for zero opacity; portable drawing
             * leaves those pixels untouched, so only pass nonzero opacity here. */
            straight_over(dest, rgb, opacity);
        }
    }
    return 1;
}


void rpkrkr_pixels_bilinear(uint8_t *dst, size_t dst_stride, const uint8_t *src, size_t src_stride,
                             size_t width, size_t height, size_t sample_width, size_t sample_height,
                             int32_t x, int32_t y, size_t source_width, size_t source_height,
                             size_t first_x, size_t first_y, size_t output_width, size_t output_height,
                             int operation, int opacity, int compensated)
{
#if defined(__clang__)
#pragma clang fp contract(off)
#endif
    /* Reuse horizontal taps with a fixed-size scratch buffer. */
    enum { block_size = 128 };
    BilinearTap columns[block_size];
    for (size_t left = 0; left < width; left += block_size) {
        size_t count = width - left < block_size ? width - left : block_size;
        for (size_t col = 0; col < count; col++) {
            columns[col] = bilinear_tap(first_x + left + col, x, source_width, output_width,
                                        sample_width, 4);
        }
        for (size_t row = 0; row < height; row++) {
            BilinearTap vertical = bilinear_tap(first_y + row, y, source_height, output_height,
                                                sample_height, src_stride);
            const uint8_t *top = src + vertical.first;
            const uint8_t *bottom = src + vertical.second;
            double upper = 1.0 - vertical.fraction;
            uint8_t *out = dst + row * dst_stride + left * 4;
            for (size_t col = 0; col < count; col++, out += 4) {
                BilinearTap horizontal = columns[col];
                const uint8_t *const samples[4] = {top + horizontal.first, top + horizontal.second,
                                                   bottom + horizontal.first, bottom + horizontal.second};
                double right = horizontal.fraction, left_weight = 1.0 - right;
                const double weights[4] = {left_weight * upper, right * upper,
                                           left_weight * vertical.fraction, right * vertical.fraction};
                uint8_t value[4];
                value[3] = (uint8_t)weighted_channel_sum(samples, weights, 4, 3, compensated);
                if (operation == 2 && !value[3]) {
                    continue;
                }
                for (size_t channel = 0; channel < 3; channel++) {
                    value[channel] = (uint8_t)weighted_channel_sum(samples, weights, 4, channel, compensated);
                }
                if (operation == 2) {
                    alpha_pixel(out, value, (unsigned)opacity);
                } else {
                    memcpy(out, value, 4);
                }
            }
        }
    }
}


typedef struct {
    size_t offsets[2];
    double weights[2];
    size_t count;
} PatchTap;


static inline PatchTap patch_tap(size_t pixel, size_t start, size_t size, size_t output, size_t stride)
{
    double center = (double)start + ((double)pixel + 0.5) * (double)size / (double)output;
    size_t last = start + size - 1;
    PatchTap result = {{0, 0}, {0.0, 0.0}, 0};
    for (size_t tap = (size_t)(center - 1.0); tap < (size_t)(center + 1.0); tap++) {
        double delta = (double)tap + 0.5 - center;
        double weight = 1.0 - (delta < 0.0 ? -delta : delta);
        if (weight <= 0.0) {
            continue;
        }
        size_t index = tap < start ? start : tap > last ? last : tap;
        size_t offset = (index - start) * stride;
        if (result.count && result.offsets[0] == offset) {
            result.weights[0] += weight;
        } else {
            size_t slot = result.count++;
            result.offsets[slot] = offset;
            result.weights[slot] = weight;
        }
    }
    if (result.count == 2) {
        double total = result.weights[0] + result.weights[1];
        result.weights[0] /= total;
        result.weights[1] /= total;
    } else {
        result.weights[0] = 1.0;
    }
    return result;
}


static void nine_patch_strip(uint8_t *dst, size_t dst_stride, const uint8_t *src, size_t src_stride,
                             size_t width, size_t height, size_t source_width, size_t source_height)
{
    uint64_t step = ((uint64_t)source_width << 16) / width;
    for (size_t y = 0; y < height; y++) {
        const uint8_t *line = src + (source_height == 1 ? 0 : y) * src_stride;
        uint8_t *out = dst + y * dst_stride;
        uint64_t position = 0;
        for (size_t x = 0; x < width; x++, position += step, out += 4) {
            if (source_width == 1) {
                memcpy(out, line, 4);
            } else {
                const uint8_t *sample = line + (size_t)(position >> 16) * 4;
                unsigned fraction = (unsigned)(position >> 8) & 255;
                for (size_t channel = 0; channel < 4; channel++) {
                    out[channel] = (uint8_t)((sample[channel] * (256 - fraction)
                                             + sample[channel + 4] * fraction) >> 8);
                }
            }
        }
    }
}


void rpkrkr_pixels_nine_patch(uint8_t *dst, size_t dst_stride, const uint8_t *src, size_t src_stride,
                              size_t width, size_t height, size_t source_x, size_t source_y,
                              size_t source_width, size_t source_height, int center, int compensated)
{
    if (!center) {
        nine_patch_strip(dst, dst_stride, src, src_stride, width, height, source_width, source_height);
        return;
    }
    /* The patch taps clamp and merge before rounding the one-pass weighted sum. */
    enum { block_size = 128 };
    PatchTap columns[block_size];
    for (size_t left = 0; left < width; left += block_size) {
        size_t count = width - left < block_size ? width - left : block_size;
        for (size_t col = 0; col < count; col++) {
            columns[col] = patch_tap(left + col, source_x, source_width, width, 4);
        }
        for (size_t row = 0; row < height; row++) {
            PatchTap vertical = patch_tap(row, source_y, source_height, height, src_stride);
            uint8_t *out = dst + row * dst_stride + left * 4;
            for (size_t col = 0; col < count; col++, out += 4) {
                const PatchTap *horizontal = columns + col;
                const uint8_t *samples[4];
                double weights[4];
                size_t taps = 0;
                for (size_t y = 0; y < vertical.count; y++) {
                    for (size_t x = 0; x < horizontal->count; x++) {
                        samples[taps] = src + vertical.offsets[y] + horizontal->offsets[x];
                        weights[taps++] = vertical.weights[y] * horizontal->weights[x];
                    }
                }
                for (size_t channel = 0; channel < 4; channel++) {
                    out[channel] = (uint8_t)(weighted_channel_sum(samples, weights, taps, channel, compensated) + 0.5);
                }
            }
        }
    }
}


typedef struct {
    const uint32_t *offsets;
    const uint32_t *indices;
    const double *weights;
} WeightedAxis;


static int weighted_axis(WeightedAxis *axis, const void *buffer, size_t bytes,
                         size_t outputs, size_t samples)
{
    if (!outputs || outputs >= bytes / sizeof(uint32_t)) {
        return 0;
    }
    const uint32_t *offsets = buffer;
    size_t count = offsets[outputs];
    uint64_t index_end = (uint64_t)outputs + 1 + count;
    uint64_t weight_start = (index_end + 1) / 2 * 8;
    if (offsets[0] || weight_start + (uint64_t)count * 8 != bytes) {
        return 0;
    }
    for (size_t i = 0; i < outputs; i++) {
        if (offsets[i] > offsets[i + 1]) {
            return 0;
        }
    }
    const uint32_t *indices = offsets + outputs + 1;
    const double *weights = (const double *)((const uint8_t *)buffer + (size_t)weight_start);
    for (size_t i = 0; i < count; i++) {
        if (indices[i] >= samples || !(weights[i] >= -4294967296.0 && weights[i] <= 4294967296.0)) {
            return 0;
        }
    }
    *axis = (WeightedAxis){offsets, indices, weights};
    return 1;
}


static inline void weighted_pixel(uint8_t value[4], const uint8_t *samples, size_t stride,
                                  WeightedAxis axis, size_t point, double divisor)
{
#if defined(__clang__)
#pragma clang fp contract(off)
#endif
    double sums[4] = {0};
    for (size_t i = axis.offsets[point]; i < axis.offsets[point + 1]; i++) {
        const uint8_t *sample = samples + axis.indices[i] * stride;
        double weight = axis.weights[i];
        for (size_t channel = 0; channel < 4; channel++) {
            sums[channel] += sample[channel] * weight;
        }
    }
    for (size_t channel = 0; channel < 4; channel++) {
        double component = sums[channel] / divisor;
        value[channel] = component < 0.0 ? 0 : component > 255.0 ? 255 : (uint8_t)component;
    }
}


static int weighted_region(uint8_t *dst, size_t dst_stride, const uint8_t *src, size_t src_stride,
                           size_t width, size_t height, size_t sample_width,
                           WeightedAxis columns, WeightedAxis rows, size_t horizontal_divisor,
                           size_t vertical_divisor, int operation, int opacity)
{
    uint8_t *scratch = calloc(sample_width, 4);
    if (!scratch) {
        return 0;
    }
    for (size_t y = 0; y < height; y++) {
        for (size_t x = 0; x < sample_width; x++) {
            weighted_pixel(scratch + x * 4, src + x * 4, src_stride, rows, y, (double)vertical_divisor);
        }
        uint8_t *out = dst + y * dst_stride;
        for (size_t x = 0; x < width; x++, out += 4) {
            if (operation == 2) {
                uint8_t value[4];
                weighted_pixel(value, scratch, 4, columns, x, (double)horizontal_divisor);
                alpha_pixel(out, value, (unsigned)opacity);
            } else {
                weighted_pixel(out, scratch, 4, columns, x, (double)horizontal_divisor);
            }
        }
    }
    free(scratch);
    return 1;
}


int rpkrkr_pixels_weighted(uint8_t *dst, size_t dst_stride, const uint8_t *src, size_t src_stride,
                            size_t width, size_t height, size_t sample_width, size_t sample_height,
                            const void *horizontal, size_t horizontal_bytes,
                            const void *vertical, size_t vertical_bytes,
                            size_t horizontal_divisor, size_t vertical_divisor, int operation, int opacity)
{
    WeightedAxis columns, rows;
    if (!horizontal_divisor || !vertical_divisor || !sample_width || sample_width > SIZE_MAX / 4 ||
        !weighted_axis(&columns, horizontal, horizontal_bytes, width, sample_width) ||
        !weighted_axis(&rows, vertical, vertical_bytes, height, sample_height)) {
        return 0;
    }
    return weighted_region(dst, dst_stride, src, src_stride, width, height, sample_width,
                           columns, rows, horizontal_divisor, vertical_divisor, operation, opacity);
}


typedef struct {
    int32_t origin, length, output, start, count;
} ResampleAxis;

typedef struct {
    int64_t first, end;
    double center;
} ResampleSpan;

/* These coordinates are bounded by the signed 32-bit axis geometry. */
static inline int64_t resample_floor(double value)
{
    int64_t integer = (int64_t)value;
    return integer - (value < (double)integer);
}

static ResampleSpan resample_span(ResampleAxis geometry, int32_t point, int area, double scale)
{
    if (area) {
        int64_t left = (int64_t)point * geometry.length;
        int64_t right = left + geometry.length;
        return (ResampleSpan){left / geometry.output,
                             (right + geometry.output - 1) / geometry.output, 0.0};
    }
    double center = geometry.origin + ((double)point + 0.5) * geometry.length / geometry.output;
    return (ResampleSpan){resample_floor(center - scale), resample_floor(center + scale), center};
}

static uint32_t *generate_resample_axis(WeightedAxis *axis, ResampleAxis geometry,
                                        int area, int compensated, size_t *budget)
{
    double scale = (double)geometry.length / geometry.output;
    if (scale < 1.0) {
        scale = 1.0;
    }
    size_t count = geometry.count;
    if (count >= *budget / sizeof(uint32_t)) {
        return NULL;
    }
    size_t capacity = 0;
    size_t max_taps = (*budget - (count + 1) * sizeof(uint32_t)) / 12;
    for (size_t i = 0; i < count; i++) {
        ResampleSpan span = resample_span(geometry, geometry.start + (int32_t)i, area, scale);
        if ((uint64_t)(span.end - span.first) > max_taps - capacity) {
            return NULL;
        }
        capacity += (size_t)(span.end - span.first);
    }
    size_t weight_offset = (count + capacity + 2) / 2 * 8;
    size_t bytes = weight_offset + capacity * sizeof(double);
    if (bytes > *budget) {
        return NULL;
    }
    uint32_t *offsets = calloc(1, bytes);
    if (!offsets) {
        return NULL;
    }
    uint32_t *indices = offsets + count + 1;
    double *weights = (double *)((uint8_t *)offsets + weight_offset);
    size_t taps = 0;
    for (size_t i = 0; i < count; i++) {
        int32_t point = geometry.start + (int32_t)i;
        ResampleSpan span = resample_span(geometry, point, area, scale);
        if (area) {
            int64_t left = (int64_t)point * geometry.length;
            int64_t right = left + geometry.length;
            for (int64_t sample = span.first; sample < span.end; sample++) {
                int64_t low = sample * geometry.output;
                int64_t high = low + geometry.output;
                indices[taps] = (uint32_t)sample;
                weights[taps++] = (double)((right < high ? right : high) - (left > low ? left : low));
            }
        } else {
            /* Merge adjacent samples clamped to the same edge. Keep the Python
             * dictionary's insertion order and its zero-weight edge samples. */
            size_t first = taps;
            for (int64_t sample = span.first; sample < span.end; sample++) {
                double distance = ((double)sample + 0.5 - span.center) / scale;
                double weight = 1.0 - (distance < 0.0 ? -distance : distance);
                if (weight < 0.0) {
                    weight = 0.0;
                }
                int64_t relative = sample - geometry.origin;
                uint32_t index = relative < 0 ? 0 : relative >= geometry.length
                    ? (uint32_t)geometry.length - 1 : (uint32_t)relative;
                if (taps > first && indices[taps - 1] == index) {
                    weights[taps - 1] += weight;
                } else {
                    indices[taps] = index;
                    weights[taps++] = weight;
                }
            }
            double total = 0.0, correction = 0.0;
            for (size_t j = first; j < taps; j++) {
                double weight = weights[j];
                double next = total + weight;
                if (compensated) {
                    correction += total >= weight ? (total - next) + weight : (weight - next) + total;
                }
                total = next;
            }
            total += correction;
            if (total > 0.0) {
                for (size_t j = first; j < taps; j++) {
                    weights[j] /= total;
                }
            } else {
                taps = first;
            }
        }
        offsets[i + 1] = (uint32_t)taps;
    }
    *axis = (WeightedAxis){offsets, indices, weights};
    *budget -= bytes;
    return offsets;
}

static int resample_span_fits(size_t stride, int32_t width, int32_t height)
{
    if (width <= 0 || height <= 0 || width > INT32_MAX / 4) {
        return 0;
    }
    size_t row = (size_t)width * 4;
    return stride >= row && (size_t)(height - 1) <= (SIZE_MAX - row) / stride;
}

int rpkrkr_pixels_weighted_resample(uint8_t *dst, size_t dst_stride, const uint8_t *src, size_t src_stride,
                                     int32_t width, int32_t height, int32_t sx, int32_t sy,
                                     int32_t sw, int32_t sh, int32_t x, int32_t y, int32_t dw, int32_t dh,
                                     int sampling, int compensated, int operation, int opacity, size_t budget)
{
    int area = sampling == 14;
    if (!dst || !src || dst == src || !resample_span_fits(dst_stride, width, height) ||
        !resample_span_fits(src_stride, sw, sh) || sx < 0 || sy < 0 ||
        sw > INT32_MAX - sx || sh > INT32_MAX - sy || x < 0 || y < 0 ||
        dw < width || dh < height || x > dw - width || y > dh - height ||
        (sampling != 2 && !area) || (area && (dw > sw || dh > sh)) ||
        (compensated != 0 && compensated != 1) || (operation != 0 && operation != 2) ||
        opacity < 0 || opacity > 255 || budget > 32 * 1024 * 1024) {
        return 0;
    }
    WeightedAxis columns, rows;
    uint32_t *column_storage = generate_resample_axis(&columns, (ResampleAxis){sx, sw, dw, x, width},
                                                     area, compensated, &budget);
    if (!column_storage) {
        return 0;
    }
    void *row_storage = generate_resample_axis(&rows, (ResampleAxis){sy, sh, dh, y, height},
                                              area, compensated, &budget);
    if (!row_storage) {
        free(column_storage);
        return 0;
    }
    size_t last_tap = columns.offsets[width];
    size_t first_column = last_tap ? columns.indices[0] : 0;
    size_t sample_width = last_tap ? columns.indices[last_tap - 1] - first_column + 1 : 0;
    int result = 0;
    if (sample_width && sample_width <= budget / 4) {
        uint32_t *indices = column_storage + width + 1;
        for (size_t tap = 0; tap < last_tap; tap++) {
            indices[tap] -= (uint32_t)first_column;
        }
        result = weighted_region(dst, dst_stride, src + first_column * 4, src_stride,
                                 width, height, sample_width, columns, rows,
                                 area ? sw : 1, area ? sh : 1, operation, opacity);
    }
    free(row_storage);
    free(column_storage);
    return result;
}
#if defined(__GNUC__) && !defined(__clang__)
#pragma GCC pop_options
#endif


static inline unsigned affine_rgb(unsigned src, unsigned dst, int operation)
{
    switch (operation) {
    case 3:
        return min_byte(src + dst);
    case 4:
        return src + dst < 255 ? 0 : src + dst - 255;
    case 5:
        return rounded_alpha_scale(src, dst);
    case 8:
        return min_byte((dst << 8) / (256 - src));
    case 9:
        return src < dst ? src : dst;
    case 10:
        return src > dst ? src : dst;
    case 11:
        return 255 - rounded_alpha_scale(255 - src, 255 - dst);
    default:
        return src;
    }
}


static inline void affine_additive_over(uint8_t *dst, const uint8_t *src, int operation,
                                         unsigned opacity, int face, int keep_alpha)
{
    unsigned alpha = operation == 1 ? opacity : rounded_alpha_scale(src[3], opacity);
    unsigned remaining = 255 - alpha;
    unsigned dest_alpha = face == 1 ? 255 : dst[3];
    unsigned combined = alpha + rounded_alpha_scale(dest_alpha, remaining);
    int additive_dest = face == 1 || face == 4;

    if (operation == 12 && opacity == 255 && !additive_dest && !dest_alpha) {
        if (!alpha) {
            memset(dst, 0, 4);
            return;
        }
        for (size_t channel = 0; channel < 3; channel++) {
            dst[channel] = min_byte((src[channel] * 255 + alpha / 2) / alpha);
        }
    } else {
        unsigned amount = operation == 12 ? opacity : alpha;
        for (size_t channel = 0; channel < 3; channel++) {
            unsigned above = rounded_alpha_scale(src[channel], amount);
            unsigned below = additive_dest ? dst[channel] : rounded_alpha_scale(dst[channel], dest_alpha);
            unsigned composed = min_byte(above + rounded_alpha_scale(below, remaining));
            dst[channel] = additive_dest ? composed : combined ?
                           min_byte((composed * 255 + combined / 2) / combined) : 0;
        }
    }
    if (!keep_alpha && face != 1) {
        dst[3] = combined;
    }
}


static inline void affine_layer_pixel(uint8_t *dst, const uint8_t *src, int operation,
                                       unsigned opacity, int face, int keep_alpha)
{
    if (operation == 12 || (face == 4 && (operation == 1 || operation == 2))) {
        affine_additive_over(dst, src, operation, opacity, face, keep_alpha);
        return;
    }
    if (operation == 2) {
        opacity = rounded_alpha_scale(src[3], opacity);
    }
    if ((operation == 1 || operation == 2) && face == 0) {
        straight_over(dst, src, opacity);
        return;
    }
    for (size_t channel = 0; channel < 3; channel++) {
        unsigned value = affine_rgb(src[channel], dst[channel], operation);
        dst[channel] = (value * opacity + dst[channel] * (255 - opacity) + 127) / 255;
    }
    if (operation == 1 && !keep_alpha) {
        dst[3] = (src[3] * opacity + dst[3] * (255 - opacity) + 127) / 255;
    }
}


static inline void affine_lerp_pixel(uint8_t *dst, const uint8_t *src, unsigned weight, int keep_alpha)
{
    size_t channels = keep_alpha ? 3 : 4;
    for (size_t channel = 0; channel < channels; channel++) {
        dst[channel] = lerp_256(src[channel], dst[channel], weight);
    }
}


static inline void affine_bitmap_pixel(uint8_t *dst, const uint8_t *src, int operation,
                                        unsigned opacity, int face, int keep_alpha)
{
    unsigned alpha;
    switch (operation) {
    case 1:
        if (opacity == 255) {
            memcpy(dst, src, 3);
            dst[3] = face == 1 ? (keep_alpha ? dst[3] : src[3]) : 255;
            return;
        }
        if (face == 1) {
            affine_lerp_pixel(dst, src, opacity, keep_alpha);
            return;
        }
        if (face != 0) {
            affine_layer_pixel(dst, src, operation, opacity, face, 0);
            return;
        }
        alpha = opacity;
        break;
    case 2:
        alpha = layer_scale(src[3], opacity);
        if (!alpha) {
            return;
        }
        if (face == 1) {
            if (!keep_alpha && alpha == 255) {
                memcpy(dst, src, 4);
            } else {
                affine_lerp_pixel(dst, src, alpha, keep_alpha);
            }
            return;
        }
        if (face == 4) {
            affine_layer_pixel(dst, src, operation, opacity, face, 0);
            return;
        }
        break;
    case 3:
        for (size_t channel = 0; channel < 3; channel++) {
            dst[channel] = min_byte(dst[channel] + layer_scale(src[channel], opacity));
        }
        if (opacity == 255 && !keep_alpha) {
            dst[3] = min_byte(dst[3] + src[3]);
        }
        return;
    default:
        if (operation != 12 || face != 0) {
            affine_layer_pixel(dst, src, operation, opacity, face, keep_alpha);
        }
        return;
    }

    fixed_point_over(dst, src, alpha);
}


static inline double affine_clamp(double value, size_t start, size_t end)
{
    if (value < (double)start) {
        return (double)start;
    }
    return value < (double)end ? value : (double)end;
}


static inline void affine_linear(uint8_t value[4], const uint8_t *src, size_t src_width,
                                  double rx, double ry, const size_t samples[4])
{
    size_t last_x = samples[2] - 1;
    size_t last_y = samples[3] - 1;
    rx = affine_clamp(rx, samples[0], last_x);
    ry = affine_clamp(ry, samples[1], last_y);
    size_t x0 = (size_t)rx;
    size_t y0 = (size_t)ry;
    size_t x1 = x0 < last_x ? x0 + 1 : x0;
    size_t y1 = y0 < last_y ? y0 + 1 : y0;
    unsigned wx = (unsigned)((rx - (double)x0) * 256);
    unsigned wy = (unsigned)((ry - (double)y0) * 256);
    wx += wx >> 7;
    wy += wy >> 7;
    const uint8_t *ul = src + (y0 * src_width + x0) * 4;
    const uint8_t *ur = src + (y0 * src_width + x1) * 4;
    const uint8_t *ll = src + (y1 * src_width + x0) * 4;
    const uint8_t *lr = src + (y1 * src_width + x1) * 4;
    for (size_t channel = 0; channel < 4; channel++) {
        unsigned upper = lerp_256(ur[channel], ul[channel], wx);
        unsigned lower = lerp_256(lr[channel], ll[channel], wx);
        value[channel] = lerp_256(lower, upper, wy);
    }
}


/* Contracting the inverse matrix products moves pixel and filter boundaries. */
#if defined(__GNUC__) && !defined(__clang__)
#pragma GCC push_options
#pragma GCC optimize ("fp-contract=off")
#endif
void rpkrkr_pixels_affine(uint8_t *dst, size_t dst_width, const uint8_t *src, size_t src_width,
                          const size_t source_rect[4], const double matrix[6], const size_t bounds[4],
                          const size_t samples[4], double determinant, int flags, int operation,
                          int opacity, int face, size_t changed[4])
{
#if defined(__clang__)
#pragma clang fp contract(off)
#endif
    size_t sx = source_rect[0], sy = source_rect[1];
    double max_u = (double)source_rect[2] - 0.5, max_v = (double)source_rect[3] - 0.5;
    double a = matrix[0], b = matrix[1], c = matrix[2], d = matrix[3], tx = matrix[4], ty = matrix[5];
    int draw = flags & RPKRKR_AFFINE_DRAW;
    int keep_alpha = flags & RPKRKR_AFFINE_HOLD_ALPHA;
    size_t first_x = bounds[2], first_y = bounds[3], last_x = 0, last_y = 0;
    for (size_t y = bounds[1]; y < bounds[3]; y++) {
        double dy = (double)y - ty;
        double cy = c * dy, ay = a * dy;
        for (size_t x = bounds[0]; x < bounds[2]; x++) {
            double dx = (double)x - tx;
            double u = (d * dx - cy) / determinant;
            double v = (ay - b * dx) / determinant;
            if (!(u >= -0.5 && u < max_u && v >= -0.5 && v < max_v)) {
                continue;
            }
            size_t px = sx + (size_t)(u + 0.5);
            size_t py = sy + (size_t)(v + 0.5);
            if (px < samples[0] || px >= samples[2] || py < samples[1] || py >= samples[3]) {
                continue;
            }
            if (changed) {
                if (x < first_x) first_x = x;
                if (y < first_y) first_y = y;
                if (x > last_x) last_x = x;
                last_y = y;
            }
            if (!draw) {
                continue;
            }
            uint8_t filtered[4];
            const uint8_t *value = src + (py * src_width + px) * 4;
            if (flags & RPKRKR_AFFINE_LINEAR) {
                affine_linear(filtered, src, src_width, (double)sx + u, (double)sy + v, samples);
                value = filtered;
            }
            uint8_t *dest = dst + (y * dst_width + x) * 4;
            if (!operation) {
                memcpy(dest, value, keep_alpha ? 3 : 4);
            } else if (flags & RPKRKR_AFFINE_BITMAP_BLEND) {
                affine_bitmap_pixel(dest, value, operation, (unsigned)opacity, face, keep_alpha);
            } else {
                affine_layer_pixel(dest, value, operation, (unsigned)opacity, face, keep_alpha);
            }
        }
    }
    if (changed) {
        if (first_x < bounds[2]) {
            changed[0] = first_x;
            changed[1] = first_y;
            /* KRKRZ includes one more column past the exclusive scanline end. */
            changed[2] = last_x + 2;
            changed[3] = last_y + 1;
        } else {
            memset(changed, 0, 4 * sizeof(*changed));
        }
    }
}
#if defined(__GNUC__) && !defined(__clang__)
#pragma GCC pop_options
#endif
