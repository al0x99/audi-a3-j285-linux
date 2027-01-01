/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Eight covered pixels of a staged draw. Only the scalar path may change
 * image->failed. No worker has a DMA handle. */
static void lab_sample8_scalar(const BxtTexture *sampler, __m256 u, __m256 v,
                               __m256 result[4], unsigned mask)
{
    float planes[4][8];
    for (unsigned i = 0; i < 8; i++) {
        float rgba[4];
        gen9_sample_mask(sampler, u[i], v[i], rgba, mask);
        for (unsigned ch = 0; ch < 4; ch++) {
            planes[ch][i] = rgba[ch];
        }
    }
    for (unsigned ch = 0; ch < 4; ch++) {
        result[ch] = _mm256_loadu_ps(planes[ch]);
    }
}

static inline bool lab_sample8_axis(__m256 p, unsigned length, unsigned wrap,
                                    __m256i *lo, __m256i *hi, __m256 *weight)
{
    __m256 x = _mm256_sub_ps(p, _mm256_set1_ps(0.5f));
    /* Match floorf, including its suppression of the inexact exception. */
    __m256 floor_x = _mm256_round_ps(x, _MM_FROUND_TO_NEG_INF |
                                        _MM_FROUND_NO_EXC);
    __m256i i = _mm256_cvttps_epi32(floor_x);
    __m256i j = _mm256_add_epi32(i, _mm256_set1_epi32(1));
    __m256i last = _mm256_set1_epi32(length - 1);
    *weight = _mm256_sub_ps(x, _mm256_cvtepi32_ps(i));
    if (wrap != 2) {
        /* Leave repeat and mirror edges to gen9_wrap. Test the sign of i
         * and the upper bound of j before clamping either tap. */
        __m256i outside = _mm256_or_si256(i, _mm256_cmpgt_epi32(j, last));
        if (_mm256_movemask_ps(_mm256_castsi256_ps(outside))) {
            return false;
        }
    }
    *lo = _mm256_min_epi32(_mm256_max_epi32(i, _mm256_setzero_si256()), last);
    *hi = _mm256_min_epi32(_mm256_max_epi32(j, _mm256_setzero_si256()), last);
    return true;
}

/* gen9_pixel in 32-bit words. Each axis is monotone, even across a
 * Y0 column (four words wide, 128 words apart) or a tile. */
static inline __m256i lab_sample8_col(__m256i x, unsigned tile)
{
    if (tile == BXT_LINEAR) {
        return x;
    }
    __m256i low = _mm256_set1_epi32(tile == BXT_TILE_Y ? 3 : 127);
    return _mm256_or_si256(_mm256_and_si256(x, low),
                           _mm256_slli_epi32(_mm256_andnot_si256(low, x),
                                             tile == BXT_TILE_Y ? 5 : 3));
}

static inline __m256i lab_sample8_row(__m256i y, const BxtSurface *s)
{
    __m256i pitch = _mm256_set1_epi32(s->pitch / 4);
    if (s->tile == BXT_LINEAR) {
        return _mm256_mullo_epi32(y, pitch);
    }
    __m256i low = _mm256_set1_epi32(s->tile == BXT_TILE_Y ? 31 : 7);
    __m256i base = _mm256_mullo_epi32(_mm256_andnot_si256(low, y), pitch);
    __m256i row = _mm256_slli_epi32(_mm256_and_si256(y, low),
                                    s->tile == BXT_TILE_Y ? 2 : 7);
    return _mm256_add_epi32(base, row);
}

/* Staged pages are separate allocations. When a group straddles a tile,
 * look up each word without invoking gen9_address or changing failed. */
static bool lab_sample8_split(const BxtImage *img, __m256i *offsets)
{
    unsigned words[8];
    memcpy(words, offsets, sizeof(words));
    for (unsigned i = 0; i < 8; i++) {
        unsigned off = words[i], p = off >> 10;
        if (p >= img->count || off >= img->surf.size / 4 || !img->pages[p]) {
            return false;
        }
        memcpy(&words[i], img->pages[p] + (off & 1023) * 4, sizeof(words[i]));
    }
    memcpy(offsets, words, sizeof(words));
    return true;
}

static inline __m256i lab_sample8_read(const uint8_t *data, __m256i offsets,
                                       bool broadcast)
{
    if (broadcast) {
        int value;
        unsigned off = _mm256_extract_epi32(offsets, 0);
        memcpy(&value, data + 4 * off, sizeof(value));
        return _mm256_set1_epi32(value);
    }
    return _mm256_i32gather_epi32((const int *)data, offsets, 4);
}

static inline bool lab_sample8_fetch(const BxtImage *img, bool single_y0,
                                     __m256i *a, __m256i *b,
                                     __m256i *c, __m256i *d)
{
    unsigned page = 0;
    if (!single_y0) {
        /* A and D bound all taps, even those with zero weight. */
        page = (unsigned)_mm256_extract_epi32(*a, 0) >> 10;
        __m256i base = _mm256_set1_epi32(page << 10);
        __m256i lo = _mm256_sub_epi32(*a, base);
        __m256i hi = _mm256_sub_epi32(*d, base);
        __m256i bounds = _mm256_or_si256(lo, hi);
        if (!_mm256_testz_si256(bounds, _mm256_set1_epi32(~1023)) ||
            page >= img->surf.size / 4096) {
            return lab_sample8_split(img, a) && lab_sample8_split(img, b) &&
                   lab_sample8_split(img, c) && lab_sample8_split(img, d);
        }
        *a = lo;
        *b = _mm256_sub_epi32(*b, base);
        *c = _mm256_sub_epi32(*c, base);
        *d = hi;
    }
    if (page >= img->count || !img->pages[page]) {
        return false;
    }
    /* Magnification can reuse four words with different weights per lane.
     * The two opposite 10-bit offsets identify the rectangle. */
    bool broadcast = false;
    if (single_y0) {
        __m256i pair = _mm256_or_si256(*a, _mm256_slli_epi32(*d, 10));
        __m256i first = _mm256_broadcastd_epi32(_mm256_castsi256_si128(pair));
        broadcast = _mm256_movemask_epi8(_mm256_cmpeq_epi32(pair, first)) == -1;
    }
    const uint8_t *data = img->pages[page];
    *a = lab_sample8_read(data, *a, broadcast);
    *b = lab_sample8_read(data, *b, broadcast);
    *c = lab_sample8_read(data, *c, broadcast);
    *d = lab_sample8_read(data, *d, broadcast);
    return true;
}

static inline __m256 lab_sample8_lerp(__m256i a, __m256i b,
                                     __m256 dx, int shift)
{
    __m256i byte = _mm256_set1_epi32(255);
    a = _mm256_and_si256(_mm256_srli_epi32(a, shift), byte);
    b = _mm256_and_si256(_mm256_srli_epi32(b, shift), byte);
    __m256 diff = _mm256_cvtepi32_ps(_mm256_sub_epi32(b, a));
    return _mm256_add_ps(_mm256_cvtepi32_ps(a), _mm256_mul_ps(dx, diff));
}

static inline __m256 lab_sample8_channel(__m256i a, __m256i b,
                                        __m256i c, __m256i d,
                                        __m256 dx, __m256 dy, int shift)
{
    __m256 top = lab_sample8_lerp(a, b, dx, shift);
    __m256 bottom = lab_sample8_lerp(c, d, dx, shift);
    __m256 delta = _mm256_mul_ps(dy, _mm256_sub_ps(bottom, top));
    __m256 value = _mm256_add_ps(top, delta);
    return _mm256_mul_ps(value, _mm256_set1_ps(1.0f / 255));
}

static inline void lab_sample8(const BxtTexture *sampler, __m256 u, __m256 v,
                               __m256 result[4], unsigned mask)
{
    const BxtImage *img = sampler->image;
    const BxtSurface *s = &img->surf;
    assert(!img->job);
    if (!sampler->uniform && (!sampler->linear || img->failed)) {
        goto scalar;
    }

    /* Validate scaled coordinates even for a cached, unmasked color. */
    __m256 x = _mm256_mul_ps(u, _mm256_set1_ps(s->width));
    __m256 y = _mm256_mul_ps(v, _mm256_set1_ps(s->height));
    __m256 sign = _mm256_set1_ps(-0.0f), limit = _mm256_set1_ps(1e9f);
    __m256 abs_x = _mm256_andnot_ps(sign, x), abs_y = _mm256_andnot_ps(sign, y);
    __m256 valid_x = _mm256_cmp_ps(abs_x, limit, _CMP_LT_OQ);
    __m256 valid_y = _mm256_cmp_ps(abs_y, limit, _CMP_LT_OQ);
    if (unlikely(_mm256_movemask_ps(_mm256_and_ps(valid_x, valid_y)) != 255)) {
        goto scalar;
    }
    if (sampler->uniform) {
        for (unsigned ch = 0; ch < 4; ch++) {
            result[ch] = _mm256_set1_ps(sampler->uniform_rgba[ch]);
        }
        return;
    }

    __m256 dx, dy;
    __m256i x0, x1, y0, y1;
    if ((s->pitch & 3) ||
        (s->tile != BXT_TILE_Y && s->tile != BXT_TILE_X &&
         s->tile != BXT_LINEAR) ||
        !lab_sample8_axis(x, s->width, sampler->wrap_s, &x0, &x1, &dx) ||
        !lab_sample8_axis(y, s->height, sampler->wrap_t, &y0, &y1, &dy)) {
        goto scalar;
    }
    /* A 32-bit gather must not overrun a page for R8 or RG8. Read the
     * containing word and shift the requested texel into its low bytes. */
    __m256i shift0 = _mm256_setzero_si256(), shift1 = shift0;
    if (s->cpp != 4) {
        if (s->cpp != 1 && s->cpp != 2) {
            goto scalar;
        }
        __m256i cpp = _mm256_set1_epi32(s->cpp), low = _mm256_set1_epi32(3);
        x0 = _mm256_mullo_epi32(x0, cpp);
        x1 = _mm256_mullo_epi32(x1, cpp);
        shift0 = _mm256_slli_epi32(_mm256_and_si256(x0, low), 3);
        shift1 = _mm256_slli_epi32(_mm256_and_si256(x1, low), 3);
        x0 = _mm256_srli_epi32(x0, 2);
        x1 = _mm256_srli_epi32(x1, 2);
    }
    x0 = lab_sample8_col(x0, s->tile);
    x1 = lab_sample8_col(x1, s->tile);
    bool single_y0 = s->tile == BXT_TILE_Y && s->size == 4096 &&
                     s->width * s->cpp <= 128 && s->height <= 32;
    if (single_y0) {
        y0 = _mm256_slli_epi32(y0, 2);
        y1 = _mm256_slli_epi32(y1, 2);
    } else {
        y0 = lab_sample8_row(y0, s);
        y1 = lab_sample8_row(y1, s);
    }

    __m256i a = _mm256_add_epi32(x0, y0), b = _mm256_add_epi32(x1, y0);
    __m256i c = _mm256_add_epi32(x0, y1), d = _mm256_add_epi32(x1, y1);
    if (!lab_sample8_fetch(img, single_y0, &a, &b, &c, &d)) {
        goto scalar;
    }
    if (s->cpp != 4) {
        a = _mm256_srlv_epi32(a, shift0);
        b = _mm256_srlv_epi32(b, shift1);
        c = _mm256_srlv_epi32(c, shift0);
        d = _mm256_srlv_epi32(d, shift1);
        mask &= (1u << s->cpp) - 1;
    }

    /* The mask names channels after the swizzle. Resolve each byte to its
     * output slot before testing its bit, then apply the alpha override. */
    bool bgr = s->fmt == BXT_BGRA8 || s->fmt == BXT_BGRX8;
    unsigned first = bgr ? 2 : 0, third = 2 - first;
    __m256 zero = _mm256_setzero_ps(), one = _mm256_set1_ps(1.0f);
    result[first] = mask & (1u << first) ?
                    lab_sample8_channel(a, b, c, d, dx, dy, 0) : zero;
    result[1] = mask & 2 ? lab_sample8_channel(a, b, c, d, dx, dy, 8) : zero;
    result[third] = mask & (1u << third) ?
                    lab_sample8_channel(a, b, c, d, dx, dy, 16) : zero;
    result[3] = mask & 8 ? lab_sample8_channel(a, b, c, d, dx, dy, 24) : one;
    if (s->channels == 0x971 || s->fmt == BXT_BGRX8) {
        result[3] = one;
    }
    return;

scalar:
    lab_sample8_scalar(sampler, u, v, result, mask);
}
