/* SPDX-License-Identifier: GPL-2.0-or-later */
static inline bool lab_fp8(void)
{
    /* F16C round trips and vector expressions were validated for the
     * default arithmetic environment. Ignore sticky exception flags. */
    const unsigned controls = _MM_MASK_MASK | _MM_ROUND_MASK |
                              _MM_FLUSH_ZERO_MASK | _MM_DENORMALS_ZERO_MASK;
    return (_mm_getcsr() & controls) == _MM_MASK_MASK;
}

/* Called only on full spans within a staged worker's own row. */
static inline __m256 lab_weight8(int64_t start, int64_t delta, float w)
{
    /* Clipped screen coordinates have magnitude < 2^24, so all integer
     * edge values and offsets are exact doubles. Round only once to FP32. */
    __m256d d = _mm256_set1_pd(delta);
    __m256d offset = _mm256_mul_pd(d, _mm256_setr_pd(0, 1, 2, 3));
    __m256d lo = _mm256_add_pd(_mm256_set1_pd(start), offset);
    __m256d hi = _mm256_add_pd(_mm256_set1_pd(start + 4 * delta), offset);
    __m256 edge = _mm256_set_m128(_mm256_cvtpd_ps(hi), _mm256_cvtpd_ps(lo));
    return _mm256_mul_ps(edge, _mm256_set1_ps(w));
}

/* Replay the eight scalar fragments on a separate linear row, initialized
 * from the same pixels. A mismatch fails the staged draw before DMA commit. */
static bool G_NO_INLINE lab_verify8(BxtRaster *r, int x, int y,
                                        int64_t ea, int64_t eb, int64_t ec,
                                        const BxtScreen *a, const BxtScreen *b,
                                        const BxtScreen *c, const __m256 out[4])
{
    uint8_t expected[32], *page = expected, *targets[8];
    BxtRaster ref;
    ref.dst = (BxtImage) {
        .pages = &page, .count = 1,
        .surf = { .fmt = r->dst.surf.fmt, .tile = BXT_LINEAR, .cpp = 4,
                  .width = 8, .height = 1, .pitch = 32, .size = 32 },
    };
    ref.blend = r->blend;
    ref.src_rgb = r->src_rgb;
    ref.dst_rgb = r->dst_rgb;
    ref.src_a = r->src_a;
    ref.dst_a = r->dst_a;
    ref.changed = 0;
    for (unsigned i = 0; i < 8; ++i) {
        targets[i] = gen9_address(&r->dst, x + i, y);
        if (!targets[i]) {
            return false;
        }
        memcpy(expected + 4*i, targets[i], 4);
        float wa = ea * a->inv_w, wb = eb * b->inv_w, wc = ec * c->inv_w;
        float norm = 1.0f / (wa + wb + wc);
        float v[4] = {0, 0, wb*norm, wc*norm}, rgba[4];
        r->ps->run(r->pixel, v, r->textures, rgba);
        for (unsigned j = 0; j < 4; ++j) {
            float actual = out[j][i];
            if (memcmp(&rgba[j], &actual, 4) &&
                !(isnan(rgba[j]) && isnan(actual))) {
                return false;
            }
        }
        gen9_output(&ref, i, 0, rgba);
        ea += (int64_t)(b->y - c->y)*256;
        eb += (int64_t)(c->y - a->y)*256;
        ec += (int64_t)(a->y - b->y)*256;
    }
    uint64_t before = r->changed;
    lab_output8(r, x, y, out);
    if (r->changed - before != ref.changed || ref.dst.failed) {
        return false;
    }
    for (unsigned i = 0; i < 8; ++i) {
        unsigned p = gen9_pixel(&r->dst.surf, x + i, y) >> 12;
        if (!r->dst.dirty[p] || memcmp(expected + 4*i, targets[i], 4)) {
            return false;
        }
    }
    return true;
}
