/* SPDX-License-Identifier: GPL-2.0-or-later */
/* A failed probe must leave the demand loader at the first pixel. Only
 * gen9_output and the scalar shader can materialize another page. */
typedef struct {
    BxtImage src[2];
    BxtTexture textures[2];
    const uint8_t *last_page;
} LabSerial8;

typedef enum {
    LAB_SERIAL8_MISS,
    LAB_SERIAL8_OK,
    LAB_SERIAL8_MISMATCH,
} LabSerial8Result;

static bool lab_serial8_init(LabSerial8 *probe, const BxtRaster *r)
{
    const BxtSurface *dst = &r->dst.surf;
    if (!r->dst.job || !r->dst.pages || r->dst.failed ||
        dst->tile != BXT_TILE_X || dst->cpp != 4 ||
        (dst->fmt != BXT_BGRA8 && dst->fmt != BXT_RGBA8 && dst->fmt != BXT_BGRX8)) {
        return false;
    }

    probe->last_page = NULL;
    for (unsigned i = 0; i < 2; ++i) {
        const BxtImage *src = &r->src[i];
        if (src->failed || (src->count && !src->pages)) {
            return false;
        }
        if (r->ps->samplers & (1u << i)) {
            /* gen9_surface bounds both intervals to 48 bits. */
            if (r->textures[i].image != src || !src->count ||
                src->pages == r->dst.pages ||
                (src->surf.address < dst->address + dst->size &&
                 dst->address < src->surf.address + src->surf.size)) {
                return false;
            }
        }
        /* Share the live page table, never the DMA handle or failure bit. */
        probe->src[i] = *src;
        probe->src[i].job = NULL;
        probe->src[i].dirty = NULL;
        probe->textures[i] = r->textures[i];
        probe->textures[i].image = &probe->src[i];
    }
    return true;
}

static inline bool lab_serial8_disjoint(LabSerial8 *probe, const uint8_t *page)
{
    if (page == probe->last_page) {
        return true;
    }
    /* gen9_stage allocates fresh, independent pages. Check preexisting
     * buffers when switching target pages, including partially staged draws. */
    uintptr_t dst = (uintptr_t)page;
    for (unsigned i = 0; i < 2; ++i) {
        const BxtImage *img = &probe->src[i];
        for (unsigned p = 0; p < img->count; ++p) {
            uintptr_t src = (uintptr_t)img->pages[p];
            if (src && (src < dst ? dst - src : src - dst) < 4096) {
                return false;
            }
        }
    }
    probe->last_page = page;
    return true;
}

/* Replay on a private row with the same starting pixels. lab_verify8
 * compares each shader lane and, for step <= 1, uses gen9_output on the row.
 * Even a mismatch or a scalar-only miss cannot touch the actual target. */
static bool G_NO_INLINE lab_serial8_verify(const BxtRaster *r, LabSerial8 *probe,
                                          int64_t ea, int64_t eb, int64_t ec,
                                          const BxtScreen *a, const BxtScreen *b,
                                          const BxtScreen *c, const __m256 out[4],
                                          __m256i old, __m256i next, unsigned changed)
{
    uint8_t row[32], *page = row, dirty = 0;
    BxtRaster ref = *r;
    ref.dst = (BxtImage) {
        .pages = &page, .count = 1, .dirty = &dirty,
        .surf = { .fmt = r->dst.surf.fmt, .tile = BXT_LINEAR, .cpp = 4,
                  .width = 8, .height = 1, .pitch = 32, .size = 32 },
    };
    memcpy(ref.textures, probe->textures, sizeof(ref.textures));
    memcpy(row, &old, sizeof(row));
    ref.changed = 0;
    return lab_verify8(&ref, 0, 0, ea, eb, ec, a, b, c, out) &&
           !ref.dst.failed && dirty && ref.changed == changed &&
           !memcmp(row, &next, sizeof(row));
}

static inline LabSerial8Result lab_serial8_try(
    LabSerial8 *probe, BxtRaster *r, LabPixel8 span, int x, int y,
    __m256 wb, __m256 wc, int64_t ea, int64_t eb, int64_t ec,
    const BxtScreen *a, const BxtScreen *b, const BxtScreen *c)
{
    BxtImage *dst = &r->dst;
    const BxtSurface *s = &dst->surf;
    /* Stay inside one 128-pixel X-tile row. Never stage a target early. */
    if (dst->failed || r->src[0].failed || r->src[1].failed ||
        x < 0 || (unsigned)x + 8 > s->width || (unsigned)y >= s->height ||
        (x & 127) > 120 || s->size < 32) {
        return LAB_SERIAL8_MISS;
    }
    unsigned off = gen9_pixel(s, x, y), p = off >> 12;
    if (off > s->size - 32 || (off & 4095) > 4096 - 32 ||
        p >= dst->count || !dst->pages[p] ||
        !lab_serial8_disjoint(probe, dst->pages[p])) {
        return LAB_SERIAL8_MISS;
    }

    __m256 out[4];
    probe->src[0].failed = probe->src[1].failed = false;
    span(r->pixel, wb, wc, probe->textures, out);
    if (probe->src[0].failed || probe->src[1].failed) {
        return LAB_SERIAL8_MISS;
    }

    uint8_t *target = dst->pages[p] + (off & 4095);
    __m256i old = _mm256_loadu_si256((const __m256i_u *)target);
    __m256i next = lab_output8_blend(r, old, out);
    __m256i same = _mm256_cmpeq_epi32(old, next);
    unsigned mask = _mm256_movemask_ps(_mm256_castsi256_ps(same)) ^ 0xff;
    unsigned changed = __builtin_popcount(mask);
    if (unlikely(r->serial8_mode == 1)) {
        bool ok = lab_serial8_verify(r, probe, ea, eb, ec, a, b, c, out,
                                     old, next, changed);
        if (probe->src[0].failed || probe->src[1].failed) {
            return LAB_SERIAL8_MISS;
        }
        if (!ok) {
            return LAB_SERIAL8_MISMATCH;
        }
    }
    if (changed) {
        _mm256_storeu_si256((__m256i_u *)target, next);
        r->changed += changed;
    }
    /* After a failed gather even unchanged pixels need permission checks. */
    if (dst->dirty) {
        dst->dirty[p] = 1;
    }
    return LAB_SERIAL8_OK;
}
