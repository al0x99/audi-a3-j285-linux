/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Eight covered pixels in a staged worker row. Keep FP contraction off. */
static inline __m256 lab_output8_saturate(__m256 v)
{
    /* MAXPS selects zero on NaN, matching the scalar v > 0 check. */
    return _mm256_min_ps(_mm256_max_ps(v, _mm256_setzero_ps()),
                         _mm256_set1_ps(1.0f));
}

static inline __m256 lab_output8_factor(unsigned f, __m256 a)
{
    __m256 one = _mm256_set1_ps(1.0f);
    return f == 1 ? one : f == 3 ? a : f == 17 ? _mm256_setzero_ps() :
           _mm256_sub_ps(one, a);
}

static inline __m256i lab_output8_channel(__m256 v, __m256 sf, __m256 df,
                                          __m256i dst)
{
    __m256 scale = _mm256_set1_ps(255.0f);
    __m256 src = _mm256_mul_ps(_mm256_mul_ps(v, sf), scale);
    __m256 sum = _mm256_add_ps(src, _mm256_mul_ps(df, _mm256_cvtepi32_ps(dst)));

    /* CVTPS2DQ follows the current rounding mode, just like lrintf. */
    return _mm256_cvtps_epi32(_mm256_min_ps(scale, sum));
}

static inline __m256i lab_output8_blend(const BxtRaster *r, __m256i old,
                                        const __m256 rgba[4])
{
    bool rgb = r->dst.surf.fmt == BXT_RGBA8;
    __m256 a = lab_output8_saturate(rgba[3]);
    __m256 sf = lab_output8_factor(r->src_rgb, a);
    __m256 df = lab_output8_factor(r->dst_rgb, a);
    __m256i byte = _mm256_set1_epi32(255);
    __m256i lo = _mm256_and_si256(old, byte);
    __m256i g = _mm256_and_si256(_mm256_srli_epi32(old, 8), byte);
    __m256i hi = _mm256_and_si256(_mm256_srli_epi32(old, 16), byte);
    __m256i alpha = _mm256_srli_epi32(old, 24);

    /* Write disables are always B, G, R, A, even on an RGBA surface. */
    if (!(r->blend & (rgb ? 4 : 1))) {
        lo = lab_output8_channel(lab_output8_saturate(rgba[rgb ? 0 : 2]),
                                 sf, df, lo);
    }
    if (!(r->blend & 2)) {
        g = lab_output8_channel(lab_output8_saturate(rgba[1]), sf, df, g);
    }
    if (!(r->blend & (rgb ? 1 : 4))) {
        hi = lab_output8_channel(lab_output8_saturate(rgba[rgb ? 2 : 0]),
                                 sf, df, hi);
    }
    if (r->dst.surf.fmt != BXT_BGRX8 && !(r->blend & 8)) {
        alpha = lab_output8_channel(a, lab_output8_factor(r->src_a, a),
                                    lab_output8_factor(r->dst_a, a), alpha);
    }
    __m256i lower = _mm256_or_si256(lo, _mm256_slli_epi32(g, 8));
    __m256i upper = _mm256_or_si256(_mm256_slli_epi32(hi, 16),
                                    _mm256_slli_epi32(alpha, 24));
    return _mm256_or_si256(lower, upper);
}

static inline __m256i lab_output8_rotate(__m256i pixels, int n)
{
    __m256i lanes = _mm256_setr_epi32(0, 1, 2, 3, 4, 5, 6, 7);
    __m256i order = _mm256_add_epi32(lanes, _mm256_set1_epi32(n));
    return _mm256_permutevar8x32_epi32(pixels, order);
}

static inline void lab_output8(BxtRaster *r, int x, int y, const __m256 rgba[4])
{
    BxtImage *dst = &r->dst;
    const BxtSurface *s = &dst->surf;
    if (unlikely(r->step <= 1 || dst->job || s->cpp != 4 || (s->pitch & 3) ||
                 (s->fmt != BXT_BGRA8 && s->fmt != BXT_BGRX8 &&
                  s->fmt != BXT_RGBA8) ||
                 (s->tile != BXT_TILE_X && s->tile != BXT_TILE_Y &&
                  s->tile != BXT_LINEAR) ||
                 x < 0 || (unsigned)x + 8 > s->width ||
                 (unsigned)y >= s->height)) {
        goto scalar;
    }

    /* Offsets increase across a row. At most two pages are involved. */
    unsigned first = gen9_pixel(s, x, y);
    unsigned mid = first + 16;
    unsigned last = first + 28;
    if (s->tile == BXT_TILE_Y) {
        /* Four pixels advance one 512-byte column, including tile edges. */
        mid = first + 512;
        last = mid + 12 + ((first & 15) ? 512 - 16 : 0);
    } else if (s->tile == BXT_TILE_X && (x & 127) > 120) {
        /* A row in an X tile holds 128 pixels. */
        mid = gen9_pixel(s, x + 4u, y);
        last = gen9_pixel(s, x + 7u, y);
    }

    unsigned p = first >> 12, q = last >> 12;
    if (unlikely(last < first || s->size < 4 ||
                 last > s->size - 4 || q >= dst->count ||
                 !dst->pages[p] || !dst->pages[q])) {
        goto scalar;
    }

    uint8_t *head = dst->pages[p] + (first & 4095);
    uint8_t *middle = NULL, *tail = NULL;
    __m128i head_mask, tail_mask;
    __m256i old;
    int skew = 0;
    if (p == q && last - first == 28) {
        old = _mm256_loadu_si256((const __m256i_u *)head);
    } else {
        /* Y0 columns and page splits both preserve 16-byte groups. For
         * unaligned starts, join the two partial groups and rotate them
         * around the full middle group. Never touch a neighboring pixel. */
        middle = dst->pages[mid >> 12] + (mid & 0xff0);
        skew = (first & 15) / 4;
        __m128i low;
        if (skew) {
            head -= 4 * skew;
            tail = dst->pages[q] + (last & 0xff0);
            tail_mask = _mm_cmpgt_epi32(_mm_set1_epi32(skew),
                                        _mm_setr_epi32(0, 1, 2, 3));
            head_mask = _mm_xor_si128(tail_mask, _mm_set1_epi32(-1));
            low = _mm_or_si128(
                _mm_maskload_epi32((const int *)head, head_mask),
                _mm_maskload_epi32((const int *)tail, tail_mask));
        } else {
            low = _mm_loadu_si128((const __m128i_u *)head);
        }
        old = _mm256_set_m128i(_mm_loadu_si128((const __m128i_u *)middle), low);
        if (skew) {
            old = lab_output8_rotate(old, skew);
        }
    }

    __m256i out = lab_output8_blend(r, old, rgba);
    __m256i same = _mm256_cmpeq_epi32(old, out);
    unsigned changed = _mm256_movemask_ps(_mm256_castsi256_ps(same)) ^ 0xff;
    if (changed) {
        r->changed += __builtin_popcount(changed);
        if (!middle) {
            _mm256_storeu_si256((__m256i_u *)head, out);
        } else {
            if (skew) {
                out = lab_output8_rotate(out, -skew);
                __m128i low = _mm256_castsi256_si128(out);
                _mm_maskstore_epi32((int *)head, head_mask, low);
                _mm_maskstore_epi32((int *)tail, tail_mask, low);
            } else {
                _mm_storeu_si128((__m128i_u *)head,
                                 _mm256_castsi256_si128(out));
            }
            _mm_storeu_si128((__m128i_u *)middle,
                             _mm256_extracti128_si256(out, 1));
        }
    }
    /* Unchanged and fully masked pixels still need write-permission checks. */
    if (dst->dirty) {
        dst->dirty[p] = 1;
        dst->dirty[q] = 1;
    }
    return;

scalar:
    for (unsigned i = 0; i < 8; ++i) {
        float pixel[4] = { rgba[0][i], rgba[1][i], rgba[2][i], rgba[3][i] };
        gen9_output(r, x + i, y, pixel);
    }
}
