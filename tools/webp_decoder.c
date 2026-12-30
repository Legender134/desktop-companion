/* Windows x64 worker for large, still WebP strips. The caller owns both
   buffers. No allocation, pixel pointer or Qt object escapes the call. */
#include <emmintrin.h>
#include <stdint.h>
#include <string.h>
#include "src/webp/decode.h"
#include "src/dsp/dsp.h"
#include "src/dec/vp8i_dec.h"
#include "src/dec/webpi_dec.h"

static inline __m128i premultiply_two(__m128i bgra, __m128i alpha) {
    __m128i x = _mm_mullo_epi16(bgra, alpha);
    x = _mm_add_epi16(x, _mm_srli_epi16(x, 8));
    return _mm_srli_epi16(_mm_add_epi16(x, _mm_set1_epi16(128)), 8);
}

/* libwebp emits color and alpha in separate passes. Combine the alpha
   write with Qt's premultiplication while these scanlines are still hot.
   Ordinary rounded division by 255 differs from Qt for 24 channel pairs. */
static int emit_qt_alpha(WEBP_CSP_MODE mode, const uint8_t *alpha, int alpha_stride,
                         int width, int rows, uint8_t *dst, int stride) {
    if (mode != MODE_bgrA || width < 1 || rows < 1 ||
        stride != width * 4 || alpha_stride < width)
        return WebPDispatchAlpha(alpha, alpha_stride, width, rows, dst, stride);

    /* dst points at the first alpha byte in a four-byte BGRA pixel. */
    uint8_t *p = dst - 3;
    const __m128i zero = _mm_setzero_si128();
    const __m128i mask = _mm_set1_epi32((int)0xff000000u);
    for (int y = 0; y < rows; ++y) {
        const uint8_t *a = alpha + (size_t)y * alpha_stride;
        int x = 0;
        for (; x + 4 <= width; x += 4, p += 16) {
            uint32_t four;
            memcpy(&four, a + x, sizeof four);
            // Empty margins and opaque interiors need no multiplication.
            if (four == 0) {
                _mm_storeu_si128((__m128i *)p, zero);
                continue;
            }
            const __m128i rgb = _mm_or_si128(_mm_loadu_si128((const __m128i *)p), mask);
            if (four == UINT32_MAX) {
                _mm_storeu_si128((__m128i *)p, rgb);
                continue;
            }
            // Duplicate each alpha over BGRA. Multiplying the fourth lane
            // (255) produces the original alpha exactly for all 256 values.
            const __m128i a16 = _mm_unpacklo_epi8(_mm_cvtsi32_si128((int)four), zero);
            const __m128i pairs = _mm_unpacklo_epi16(a16, a16);
            const __m128i lo = premultiply_two(_mm_unpacklo_epi8(rgb, zero), _mm_unpacklo_epi32(pairs, pairs));
            const __m128i hi = premultiply_two(_mm_unpackhi_epi8(rgb, zero), _mm_unpackhi_epi32(pairs, pairs));
            _mm_storeu_si128((__m128i *)p, _mm_packus_epi16(lo, hi));
        }
        for (; x < width; ++x, p += 4) {
            p[3] = a[x];
            for (int c = 0; c < 3; ++c) {
                const unsigned value = (unsigned)p[c] * p[3];
                p[c] = (uint8_t)((value + (value >> 8) + 128u) >> 8);
            }
        }
    }
    return 0;  /* This block needs no further alpha multiplication. */
}

enum { BLOCK_PIXELS = 128 };

static inline int transparent_pair(const uint8_t *top, const uint8_t *bottom) {
    __m128i a = _mm_setzero_si128(), b = _mm_setzero_si128();
    for (int i = 0; i < BLOCK_PIXELS; i += 16) {
        a = _mm_or_si128(a, _mm_loadu_si128((const __m128i *)(top + i)));
        b = _mm_or_si128(b, _mm_loadu_si128((const __m128i *)(bottom + i)));
    }
    const __m128i empty = _mm_cmpeq_epi8(_mm_setzero_si128(), _mm_or_si128(a, b));
    return _mm_movemask_epi8(empty) == 0xffff;
}

/* Large effects often leave most of the canvas transparent. Keep libwebp's
   full-resolution fancy interpolation for every potentially visible pixel,
   but emit zero BGRA directly for runs where both alpha rows are clear. */
static void emit_sparse_pair(
    WebPUpsampleLinePairFunc convert, const VP8Io *io, WebPDecParams *p,
    const uint8_t *y0, const uint8_t *y1, const uint8_t *u0, const uint8_t *v0,
    const uint8_t *u1, const uint8_t *v1, uint8_t *dst0, uint8_t *dst1, int width) {
    const WebPDecBuffer *output = p->output;
    const WebPRGBABuffer *buf = &output->u.RGBA;
    if (!io->a || width < 512 || width != io->width || io->use_scaling ||
        output->colorspace != MODE_bgrA || buf->stride != width * 4 ||
        output->width != width || output->height != io->height) {
        convert(y0, y1, u0, v0, u1, v1, dst0, dst1, width);
        return;
    }
    // Fancy interpolation finishes the preceding row one call late. As in
    // GetAlphaSourceRow, the decoded alpha plane retains that previous row.
    const ptrdiff_t row = (dst0 - buf->rgba) / buf->stride;
    const uint8_t *a0 = io->a + (row - io->mb_y) * width;
    const uint8_t *a1 = y1 ? a0 + width : a0;
    // This decode's row pairs now include alpha. Do not multiply them twice.
    p->emit_alpha = NULL;
    for (int start = 0, end; start < width; start = end) {
        end = start;
        if (end + BLOCK_PIXELS <= width && transparent_pair(a0 + end, a1 + end)) {
            do {
                end += BLOCK_PIXELS;
            } while (end + BLOCK_PIXELS <= width && transparent_pair(a0 + end, a1 + end));
            memset(dst0 + 4 * start, 0, 4 * (end - start));
            if (dst1) memset(dst1 + 4 * start, 0, 4 * (end - start));
            continue;
        }
        do {
            end += BLOCK_PIXELS;
        } while (end + BLOCK_PIXELS <= width && !transparent_pair(a0 + end, a1 + end));
        if (end + BLOCK_PIXELS > width) end = width;

        // Start on a chroma pair and include one neighbor on either side.
        // The extra pixels lie in a transparent run, never a visible span.
        const int left = start ? start - 2 : 0;
        const int right = end < width ? end + 1 : end;
        const int uv = left / 2, len = right - left;
        convert(y0 + left, y1 ? y1 + left : NULL, u0 + uv, v0 + uv, u1 + uv, v1 + uv,
                dst0 + 4 * left, dst1 ? dst1 + 4 * left : NULL, len);
        emit_qt_alpha(MODE_bgrA, a0 + left, width, len, 1, dst0 + 4 * left + 3, len * 4);
        if (dst1) emit_qt_alpha(MODE_bgrA, a1 + left, width, len, 1, dst1 + 4 * left + 3, len * 4);
    }
}

/* Private, hash-pinned libwebp 1.6.0. Only wrap EmitFancyRGB's local line
   converter and io_dec.c's alpha dispatch. No global DSP table is changed. */
#define upsample(...) emit_sparse_pair(upsample, io, p, __VA_ARGS__)
#define WebPDispatchAlpha(...) emit_qt_alpha(colorspace, __VA_ARGS__)
#include "src/dec/io_dec.c"
#undef WebPDispatchAlpha
#undef upsample

/* Keep uncommon containers, animation, profiles and metadata on the Qt
   path. Load little-endian lengths without assuming pointer alignment. */
static uint32_t length_at(const uint8_t *p) {
    uint32_t n;
    memcpy(&n, p, sizeof n);
    return n;
}

static int simple_alpha_strip(const uint8_t *data, size_t size) {
    if (size < 46 || memcmp(data, "RIFF", 4) || length_at(data + 4) != size - 8 ||
        memcmp(data + 8, "WEBPVP8X", 8) || length_at(data + 16) != 10 ||
        length_at(data + 20) != 0x10 || memcmp(data + 30, "ALPH", 4)) return 0;
    const size_t alpha = length_at(data + 34);
    const size_t pos = 38 + alpha + (alpha & 1);
    if (pos > size - 8 || memcmp(data + pos, "VP8 ", 4)) return 0;
    const size_t payload = length_at(data + pos + 4);
    return payload + (payload & 1) == size - pos - 8;
}

__declspec(dllexport)
int dc_decode_webp_v1(const uint8_t *data, size_t size, uint8_t *out, size_t capacity,
                      int width, int height, int threaded) {
    if (!data || !out || width < 1 || width > 16383 || height < 1 || height > 16383 ||
        capacity < (size_t)width * height * 4 || !simple_alpha_strip(data, size)) return 0;
    WebPDecoderConfig config;
    if (!WebPInitDecoderConfig(&config) ||
        WebPGetFeatures(data, size, &config.input) != VP8_STATUS_OK ||
        config.input.width != width || config.input.height != height ||
        !config.input.has_alpha || config.input.has_animation) return 0;
    config.output.colorspace = MODE_bgrA;
    config.output.is_external_memory = 1;
    config.output.u.RGBA.rgba = out;
    config.output.u.RGBA.stride = width * 4;
    config.output.u.RGBA.size = (size_t)width * height * 4;
    config.options.use_threads = threaded;
    const VP8StatusCode status = WebPDecode(data, size, &config);
    WebPFreeDecBuffer(&config.output);
    return status == VP8_STATUS_OK;
}
