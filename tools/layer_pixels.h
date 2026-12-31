#ifndef RPKRKR_LAYER_PIXELS_H
#define RPKRKR_LAYER_PIXELS_H

#include <stddef.h>
#include <stdint.h>

#if defined(_WIN32)
#define RPKRKR_PIXELS_EXPORT __declspec(dllexport)
#elif defined(__GNUC__)
#define RPKRKR_PIXELS_EXPORT __attribute__((visibility("default")))
#else
#define RPKRKR_PIXELS_EXPORT
#endif

/*
 * Pixel planes contain straight RGBA bytes. Pointers and strides are in bytes,
 * coordinates are in pixels, and opacity is an integer from 0 to 255.
 * The caller validates rectangles, buffer extents and nearest offsets.
 * Source and destination extents must not overlap. Calls share no mutable
 * state and can write disjoint output blocks of the same plane in parallel.
 */
RPKRKR_PIXELS_EXPORT uint32_t rpkrkr_pixels_abi(void);

/* Optional ABI 1 arithmetic on flat image buffers. */
RPKRKR_PIXELS_EXPORT int rpkrkr_pixels_alpha_box_u8(
    uint8_t *dst, const uint8_t *src, uint32_t width, uint32_t height, uint32_t radius);
RPKRKR_PIXELS_EXPORT int rpkrkr_pixels_png_unfilter(
    uint8_t *dst, const uint8_t *src, uint32_t width, uint32_t height, uint32_t channels,
    uint32_t depth, uint32_t scale);
RPKRKR_PIXELS_EXPORT int rpkrkr_pixels_bmp_dither(
    uint8_t *dst, const uint8_t *src, uint32_t width, uint32_t height, uint32_t stride);

/* RGB operations 3, 9 and 10; compositor also accepts 4, 5, 8 and 11. */
RPKRKR_PIXELS_EXPORT void rpkrkr_pixels_rgb(
    uint8_t *dst, size_t dst_stride, const uint8_t *src, size_t src_stride,
    size_t width, size_t height, int operation, int opacity, int composite);

/* Optional ABI 1 kernel for Photoshop layer modes 13-28 except soft light (20). */
RPKRKR_PIXELS_EXPORT void rpkrkr_pixels_photoshop(
    uint8_t *dst, size_t dst_stride, const uint8_t *src, size_t src_stride,
    size_t width, size_t height, int operation, int opacity);

/* Use the host's exact soft-light curve, indexed by (source << 8) | destination. */
RPKRKR_PIXELS_EXPORT void rpkrkr_pixels_photoshop_soft_light(
    uint8_t *dst, size_t dst_stride, const uint8_t *src, size_t src_stride,
    size_t width, size_t height, int opacity, const uint8_t table[256 * 256]);

/* target_x is the first column in the destination bitmap. */
RPKRKR_PIXELS_EXPORT void rpkrkr_pixels_opaque_over(
    uint8_t *dst, size_t dst_stride, const uint8_t *src, size_t src_stride,
    size_t width, size_t height, size_t target_x, int opacity);

RPKRKR_PIXELS_EXPORT void rpkrkr_pixels_alpha(
    uint8_t *dst, size_t dst_stride, const uint8_t *src, size_t src_stride,
    size_t width, size_t height, int opacity);

/* Optional ABI 1 source-over for plain RGBA copies or fixed-point Bitmap and
 * child Layer alpha blits. The two paths have different opacity, color and
 * alpha rounding and different behavior for RGB behind zero alpha. */
RPKRKR_PIXELS_EXPORT void rpkrkr_pixels_over(
    uint8_t *dst, size_t dst_stride, const uint8_t *src, size_t src_stride,
    size_t width, size_t height, int opacity, int fixed_point);

/* Optional ABI 1 kernel for an additive-alpha source and destination. */
RPKRKR_PIXELS_EXPORT void rpkrkr_pixels_additive(
    uint8_t *dst, size_t dst_stride, const uint8_t *src, size_t src_stride,
    size_t width, size_t height, int opacity, int keep_alpha);

/* Optional ABI 1 compositor for a straight-alpha child drawn into a face-4
 * bitmap. The fixed-point coverage check precedes the rounded additive-alpha
 * composition used by blend_layer_pixel. */
RPKRKR_PIXELS_EXPORT void rpkrkr_pixels_layer_alpha_over_fixed(
    uint8_t *dst, size_t dst_stride, const uint8_t *src, size_t src_stride,
    size_t width, size_t height, int opacity);

/* Blend two packed RGBA images with independent sample columns, sample rows,
 * and per-row column offsets. Each row contains (sample_y, delta_x). Sample
 * coordinates are relative to (origin_x, origin_y). Samples outside the effect
 * width use background, and samples outside the image use transparent black.
 * The optional coverage table contains 256*256 entries. The caller supplies
 * right-left columns and 2*(bottom-top) row entries. The output plane must not
 * overlap either input plane. Each plane contains width*height*4 bytes. Invalid geometry returns 0
 * without changing the output. */
RPKRKR_PIXELS_EXPORT int rpkrkr_pixels_mapped_lerp(
    uint8_t *dst, const uint8_t *first, const uint8_t *second, int32_t width, int32_t height,
    int32_t left, int32_t top, int32_t right, int32_t bottom, int32_t origin_x, int32_t origin_y,
    int32_t effect_width, const int32_t *columns, const int32_t *rows,
    uint32_t background, uint32_t ratio, const uint8_t *coverage);

/* Optional ABI 1 renderer for ordered signed 16.16 RGBA scanline spans.
 * Each record contains (y, left, exclusive right, source x/y, step x/y,
 * input plane index, gloss ratio). The input holds count*9 int32_t fields.
 * If wrap is 1, sampling uses the effect
 * bitmap's linear addresses. Each RGBA plane contains width*height*4 bytes,
 * and the output does not overlap either frozen input. On return 0, the
 * output is unchanged. */
RPKRKR_PIXELS_EXPORT int rpkrkr_pixels_extrans_spans(
    uint8_t *dst, const uint8_t *first, const uint8_t *second,
    int32_t width, int32_t height, int32_t left, int32_t top, int32_t right, int32_t bottom,
    int32_t ox, int32_t oy, int32_t effect_width, int32_t effect_height, uint32_t color,
    uint32_t white, int32_t wrap, const int32_t *records, int32_t count);

/* Optional ABI 1 mirror sampler with the extrans ripple blend. Grid shape is
 * max(cx, w-cx) by max(cy, h-cy), with uint32_t direction entries. Moves has
 * (mask+1) signed int32_t pairs. The caller supplies both complete tables
 * and RGBA buffers with the span renderer's layout.
 * On return 0, the output is unchanged. */
RPKRKR_PIXELS_EXPORT int rpkrkr_pixels_extrans_ripple(
    uint8_t *dst, const uint8_t *first, const uint8_t *second,
    int32_t width, int32_t height, int32_t left, int32_t top, int32_t right, int32_t bottom,
    int32_t ox, int32_t oy, int32_t w, int32_t h, int32_t cx, int32_t cy, uint32_t ratio,
    int32_t transparent, int32_t margin, uint32_t mask, const uint32_t *grid, const int32_t *moves);

/* Optional ABI 1 kernels on packed RGBA planes. The RGB key is 0xRRGGBB. */
RPKRKR_PIXELS_EXPORT void rpkrkr_pixels_color_key(uint8_t *data, size_t count, uint32_t rgb);

/* Diff modes 0/1 count visible differences, with 1 filling bounds for a nonzero
 * count. Paint modes 6/10/14 color same/changed/both groups after reading both
 * current pixels. Colors have R in the low byte. Identical buffers may alias. */
RPKRKR_PIXELS_EXPORT uint32_t rpkrkr_pixels_diff_rgba(
    uint8_t *target, const uint8_t *reference, uint32_t width, uint32_t height,
    int mode, uint32_t same, uint32_t changed, uint32_t bounds[4]);

/* Opaque area reduction. Average each RGB row first, then average those rows.
 * Both divisions truncate. Partial blocks at the right and bottom are valid.
 * Source and destination must not overlap. The step is positive along each axis.
 * Each output axis is ceil(source axis / step), including the last partial block. */
RPKRKR_PIXELS_EXPORT void rpkrkr_pixels_fast_shrink(
    uint8_t *output, const uint8_t *source, uint32_t sw, uint32_t sh,
    uint32_t dw, uint32_t dh, uint32_t step_x, uint32_t step_y);

/* Optional ABI 1 for shrinkCopy.dll. Rectangles are clipped by the caller.
 * The two full RGBA planes have width*height*4 bytes and do not overlap.
 * Each map consists of a total and tap offset for each destination position,
 * a final end offset, and then (position, alpha weight, RGB weight) per tap.
 * Offsets count taps and words count uint32_t values. On return 0, dst is
 * unchanged. Both the weights and accumulations follow unsigned arithmetic. */
RPKRKR_PIXELS_EXPORT int rpkrkr_pixels_shrink_copy(
    uint8_t *dst, const uint8_t *src, uint32_t dst_width, uint32_t dst_height,
    uint32_t src_width, uint32_t src_height, uint32_t dx, uint32_t dy, uint32_t dw, uint32_t dh,
    const uint32_t *x_map, size_t x_words, const uint32_t *y_map, size_t y_words);

/* Distinct packed RGBA planes, with caller-clipped rows and no overlap.
 * Mode 0 scales alpha, 1 scales RGBA and 2 copies source pixels whose alpha
 * meets the threshold. This uses layerExBTOA's exact 8-bit fixed-point rule. */
RPKRKR_PIXELS_EXPORT int rpkrkr_pixels_btoa_rect(
    uint8_t *dst, size_t dst_stride, const uint8_t *src, size_t src_stride,
    size_t width, size_t height, unsigned mode, unsigned threshold);

/* Extend RGB in synchronous four-neighbor rounds. Preserve every alpha byte.
 * The input holds width*height*4 bytes. Allocation failure preserves all bytes. */
RPKRKR_PIXELS_EXPORT int rpkrkr_pixels_ooze_color(uint8_t *data, uint32_t width, uint32_t height, uint32_t levels);

/* Optional ABI 1 for the LayerExDraw straight-RGBA fractional sampler.
 * options contains the six inverse coefficients followed by the four source
 * rectangle coordinates as double values. The RGBA planes are complete and
 * do not overlap. Bounds are clipped destination coordinates with exclusive
 * right and bottom. sum_mode 1 selects the compatible CPython compensated
 * accumulation. Invalid requests leave dst unchanged. */
RPKRKR_PIXELS_EXPORT int rpkrkr_pixels_draw_bitmap_rgba(uint8_t *dst, const uint8_t *src,
    uint32_t width, uint32_t height, uint32_t sw, uint32_t sh,
    uint32_t left, uint32_t top, uint32_t right, uint32_t bottom,
    const double options[10], uint32_t sum_mode);

/* Optional ABI 1 renderer for the layerExAreaAverage 12-bit area filter.
 * Each full image plane contains width*height*4 bytes. The destination
 * does not overlap the source, and each rectangle is inside its plane.
 * Coordinates here have already been clipped by the caller. The last
 * source column and row do not contribute. On return 0, dst is unchanged. */
RPKRKR_PIXELS_EXPORT int rpkrkr_pixels_stretch_copy_aa(
    uint8_t *dst, const uint8_t *src, int32_t dst_width, int32_t dst_height,
    int32_t src_width, int32_t src_height, int32_t dx, int32_t dy,
    int32_t dw, int32_t dh, int32_t sx, int32_t sy, int32_t sw, int32_t sh);


/* Optional ABI 1 in-place RGB filter that preserves alpha. */
/* Optional ABI 1. Draw AGG Hermite coverage into packed RGBA. The command buffer
 * uses 40-byte little-endian records: u32 target index, 4 i32 projected endpoints
 * in source 1/256 px, u8 count, u8 span length, 2 pad bytes, 16 coverages. */
RPKRKR_PIXELS_EXPORT int rpkrkr_pixels_perspective_spans(
    uint8_t *target, const uint8_t *source, uint32_t width, uint32_t height, uint32_t sw, uint32_t sh,
    const uint8_t *segments, size_t length);

/* Optional ABI 1. Modulate packed RGBA without touching any alpha. */
RPKRKR_PIXELS_EXPORT int rpkrkr_pixels_modulate_rgba(
    uint8_t *target, size_t count, double hue, double saturation, double lightness);

RPKRKR_PIXELS_EXPORT void rpkrkr_pixels_grayscale(
    uint8_t *dst, size_t dst_stride, size_t width, size_t height);

/* Layer.convertType alpha quantization. The alpha byte is preserved. */
RPKRKR_PIXELS_EXPORT void rpkrkr_pixels_convert_alpha(
    uint8_t *dst, size_t dst_stride, size_t width, size_t height, int additive);

/* Presentation conversion preserves the RGB of fully transparent and opaque pixels. */
RPKRKR_PIXELS_EXPORT void rpkrkr_pixels_straight_alpha_for_blit(
    uint8_t *dst, size_t dst_stride, size_t width, size_t height);

/* Reverse the full RGBA pixels within each destination row. */
RPKRKR_PIXELS_EXPORT void rpkrkr_pixels_flip_horizontal(
    uint8_t *dst, size_t dst_stride, size_t width, size_t height);

/* src starts at (source_x, source_y). A strip can read one additional source pixel per row. */
RPKRKR_PIXELS_EXPORT void rpkrkr_pixels_nine_patch(
    uint8_t *dst, size_t dst_stride, const uint8_t *src, size_t src_stride,
    size_t width, size_t height, size_t source_x, size_t source_y,
    size_t source_width, size_t source_height, int center, int compensated);

/* Three consecutive 256-entry byte tables in red, green, blue order. */
RPKRKR_PIXELS_EXPORT void rpkrkr_pixels_gamma(
    uint8_t *dst, size_t dst_stride, size_t width, size_t height,
    const uint8_t tables[3 * 256], int additive);

/* Select an RGB entry using the rounded average of min(RGB) and max(RGB).
 * Mix it into RGB with weight in [0,256]. Alpha is untouched. */
RPKRKR_PIXELS_EXPORT void rpkrkr_pixels_lightness_rgb(
    uint8_t *dst, size_t dst_stride, size_t width, size_t height,
    const uint8_t palette[3 * 256], int weight);

/* Optional ABI 1 color fill. Color is AARRGGBB, face is 0, 1 or 4, opacity is
 * -255 through 255. Negative opacity is unsupported on face 4. */
RPKRKR_PIXELS_EXPORT void rpkrkr_pixels_fill(
    uint8_t *dst, size_t dst_stride, size_t width, size_t height,
    uint32_t color, int face, int opacity);

/* Mask starts at the selected channel. Step 1 is an 8-bit plane and step 4
 * selects one RGBA channel. Operation 0 replaces alpha, 1 multiplies alpha
 * and 2 multiplies all four additive-alpha channels. */
RPKRKR_PIXELS_EXPORT void rpkrkr_pixels_mask(
    uint8_t *dst, size_t dst_stride, const uint8_t *mask, size_t mask_stride,
    size_t width, size_t height, size_t mask_step, int operation);

/* Clip both pointers to the first pixel. target_alignment is the pixel index
 * modulo four. Levels is 0 for a plain mask or 65/256 for bitmap glyphs.
 * Positive bitmap paint on face 0 uses a levels-by-256 host weight table. */
RPKRKR_PIXELS_EXPORT void rpkrkr_pixels_glyph_paint(
    uint8_t *dst, size_t dst_stride, const uint8_t *mask, size_t mask_stride,
    size_t width, size_t height, size_t target_alignment, uint32_t color,
    int opacity, int face, int hold_alpha, int levels, const uint8_t *weights);

/* Packed input and output masks. Radius is 1-127 and output dimensions are
 * width + 2*radius by height + 2*radius. */
RPKRKR_PIXELS_EXPORT void rpkrkr_pixels_glyph_shadow(
    uint8_t *dst, const uint8_t *mask, size_t width, size_t height,
    int radius, int level, int maximum);

/*
 * src_x[x] is a column's byte offset and src_y[y] is a row's byte offset;
 * SIZE_MAX in either array skips those destination pixels. Operation 0 copies
 * RGBA, 1 copies RGB and sets alpha to 255, 2 uses straight alpha and 3, 9,
 * and 10 apply the RGB blit rules. The starting destination may be clipped.
 */
RPKRKR_PIXELS_EXPORT void rpkrkr_pixels_nearest(
    uint8_t *dst, size_t dst_stride, const uint8_t *src,
    const size_t *src_x, const size_t *src_y, size_t width, size_t height,
    int operation, int opacity);

/* Both planes are full images with width*4 byte strides. Returns 1 on success;
 * returns 0 before writing on invalid bounds or insufficient scratch space. */
RPKRKR_PIXELS_EXPORT int rpkrkr_pixels_box_blur(
    uint8_t *dst, const uint8_t *src, size_t width, size_t height,
    size_t left, size_t top, size_t right, size_t bottom,
    size_t radius_x, size_t radius_y, int weighted, int fixed_point);

/* Reuse a caller-owned scratch buffer of four int64_t sums per column.
 * Each concurrent call needs separate scratch. No scratch contents are read
 * before they have been initialized. */
RPKRKR_PIXELS_EXPORT int rpkrkr_pixels_box_blur_workspace(
    uint8_t *dst, const uint8_t *src, size_t width, size_t height,
    size_t left, size_t top, size_t right, size_t bottom,
    size_t radius_x, size_t radius_y, int weighted, int fixed_point,
    int64_t *scratch, size_t scratch_columns);

/* Optional ABI 1 stretch kernel. The source pointer starts at the clipped
 * sample rectangle. x/y are the unclipped source origin, and first_x/first_y
 * are the first output coordinates relative to the unclipped destination.
 * Operation 0 copies RGBA, 2 composites straight alpha. compensated selects
 * the float summation used by CPython 3.12 and later. */
RPKRKR_PIXELS_EXPORT void rpkrkr_pixels_bilinear(
    uint8_t *dst, size_t dst_stride, const uint8_t *src, size_t src_stride,
    size_t width, size_t height, size_t sample_width, size_t sample_height,
    int32_t x, int32_t y, size_t source_width, size_t source_height,
    size_t first_x, size_t first_y, size_t output_width, size_t output_height,
    int operation, int opacity, int compensated);

/* Optional ABI 1 separable stretch kernel, with byte truncation between
 * passes. Each aligned axis buffer contains output_count+1 uint32_t offsets,
 * then uint32_t sample indices, then double weights aligned to eight bytes.
 * A zero return leaves the destination untouched. */
/* Optional ABI 1 region sampler for triangular (2) or area (14) weights.
 * dst and src begin at the clipped target and source rectangles. sx and sy
 * describe the source origin for exact floating-point tap placement. x and y
 * are offsets inside the full dw by dh destination. budget limits scratch and
 * generated tables in bytes. On failure the destination remains unmodified. */
RPKRKR_PIXELS_EXPORT int rpkrkr_pixels_weighted_resample(
    uint8_t *dst, size_t dst_stride, const uint8_t *src, size_t src_stride,
    int32_t width, int32_t height, int32_t sx, int32_t sy, int32_t sw, int32_t sh,
    int32_t x, int32_t y, int32_t dw, int32_t dh,
    int sampling, int compensated, int operation, int opacity, size_t budget);

RPKRKR_PIXELS_EXPORT int rpkrkr_pixels_weighted(
    uint8_t *dst, size_t dst_stride, const uint8_t *src, size_t src_stride,
    size_t width, size_t height, size_t sample_width, size_t sample_height,
    const void *horizontal, size_t horizontal_bytes, const void *vertical, size_t vertical_bytes,
    size_t horizontal_divisor, size_t vertical_divisor, int operation, int opacity);

enum {
    RPKRKR_AFFINE_LINEAR = 1,
    RPKRKR_AFFINE_HOLD_ALPHA = 2,
    RPKRKR_AFFINE_BITMAP_BLEND = 4,
    RPKRKR_AFFINE_DRAW = 8,
};

/* Optional ABI 1 kernel. source_rect is x/y/width/height; bounds and samples
 * are left/top/right/bottom. matrix is a/b/c/d/tx/ty. Op 0 copies pixels.
 * Either pixel pointer may be NULL if DRAW is unset. A non-NULL changed
 * receives the update rectangle, or all zeroes when nothing is mapped. */
RPKRKR_PIXELS_EXPORT void rpkrkr_pixels_affine(
    uint8_t *dst, size_t dst_width, const uint8_t *src, size_t src_width,
    const size_t source_rect[4], const double matrix[6], const size_t bounds[4],
    const size_t samples[4], double determinant, int flags, int operation,
    int opacity, int face, size_t changed[4]);

#endif
