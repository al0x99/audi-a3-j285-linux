/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Broxton SIMD8 path for single-sample, indexed triangles. The optional
 * private cache is compiled from EU instructions, never from a GL trace.
 * An unrecognized kernel or state leaves the originating batch pending. */
#if __has_include("mmi_eu_cache.inc")

typedef struct {
    BxtImage *image;
    unsigned wrap_s, wrap_t;
    bool linear, uniform;
    float uniform_rgba[4];
} BxtTexture;

typedef struct {
    bool pixel;
    uint32_t length, crc, samplers, scalar_end;
    uint64_t vectors;
    uint32_t writes;
    const char *code;
    void (*run)(const float *, const float *, const BxtTexture *, float *);
} BxtKernel;

static inline float gen9_saturate(float f)
{
    return f > 0 ? MIN(1.0f, f) : 0.0f;
}

static inline float gen9_half(float f)
{
    return (float)(_Float16)f;
}

static inline int gen9_wrap(int x, int length, unsigned mode)
{
    if ((unsigned)x < (unsigned)length) {
        return x;
    }
    if (mode == 2) {
        return x < 0 ? 0 : length-1;
    }
    int period = mode ? length*2 : length;
    x %= period;
    x += x < 0 ? period : 0;
    return x >= length ? period-1-x : x;
}

static inline const uint8_t *gen9_texel(const BxtTexture *sampler, int x, int y)
{
    static const uint8_t black[4];
    BxtImage *img = sampler->image;
    uint8_t *p = gen9_address(img, gen9_wrap(x, img->surf.width, sampler->wrap_s),
                             gen9_wrap(y, img->surf.height, sampler->wrap_t));
    return p ? p : black;
}

static void gen9_sample_mask(const BxtTexture *sampler, float u, float v,
                             float *result, unsigned mask)
{
    const BxtSurface *src = &sampler->image->surf;
    float x = u * src->width, y = v * src->height;
    if (unlikely(!(fabsf(x) < 1e9f && fabsf(y) < 1e9f))) {
        memset(result, 0, 4 * sizeof(*result));
        sampler->image->failed = true;
        return;
    }
    if (sampler->uniform) {
        memcpy(result, sampler->uniform_rgba, sizeof(sampler->uniform_rgba));
        return;
    }
    result[0] = result[1] = result[2] = 0;
    result[3] = 1;
    if (sampler->linear) {
        x -= 0.5f;
        y -= 0.5f;
        int col = floorf(x), row = floorf(y);
        float dx = x - col, dy = y - row;
        const uint8_t *a = gen9_texel(sampler, col, row);
        const uint8_t *b, *c, *d;
        unsigned next_byte = (unsigned)(col + 1) * src->cpp;
        /* In a single resident Y0 tile, rows advance by 16 bytes.
         * Crossing a 16-byte column advances its base by 512 bytes. */
        if (src->tile == BXT_TILE_Y && !sampler->image->failed &&
            (unsigned)col < src->width - 1 && (unsigned)row < src->height - 1 &&
            (next_byte & 127) && (row & 31) != 31) {
            b = a + src->cpp + ((next_byte & 15) ? 0 : 512 - 16);
            c = a + 16;
            d = b + 16;
        } else {
            b = gen9_texel(sampler, col+1, row);
            c = gen9_texel(sampler, col, row+1);
            d = gen9_texel(sampler, col+1, row+1);
        }
        /* The EU mask describes the channels after the texture swizzle. */
        if (src->fmt == BXT_BGRX8 || src->fmt == BXT_BGRA8) {
            mask = (mask & 10u) | ((mask & 1u) << 2) | ((mask & 4u) >> 2);
        }
        mask &= (1u << src->cpp) - 1;
        for (; mask; mask &= mask - 1) {
            unsigned ch = __builtin_ctz(mask);
            float top = a[ch] + dx * (b[ch] - a[ch]);
            float bottom = c[ch] + dx * (d[ch] - c[ch]);
            result[ch] = (top + dy * (bottom - top)) * (1.0f / 255);
        }
    } else {
        const uint8_t *p = gen9_texel(sampler, floorf(x), floorf(y));
        for (unsigned ch = 0; ch < src->cpp; ++ch) {
            result[ch] = p[ch] * (1.0f / 255);
        }
    }
    if (src->fmt == BXT_BGRX8 || src->fmt == BXT_BGRA8) {
        float r = result[0];
        result[0] = result[2];
        result[2] = r;
    }
    if (src->channels == 0x971 || src->fmt == BXT_BGRX8) {
        result[3] = 1;
    }
}

static inline void gen9_sample(const BxtTexture *sampler, float u, float v,
                               float *result)
{
    gen9_sample_mask(sampler, u, v, result, 15u);
}

#include "mmi_eu_cache.inc"

static const BxtKernel *gen9_kernel(GpuJob *job, uint64_t address, bool ps)
{
    uint8_t code[64];
    if (!job_rw(job, false, address, code, sizeof(code), false)) {
        return NULL;
    }
    for (unsigned i = 0; i < G_N_ELEMENTS(gen9_catalog); ++i) {
        const BxtKernel *k = &gen9_catalog[i];
        if (k->pixel != ps || k->length < sizeof(code) || memcmp(code, k->code, sizeof(code))) {
            continue;
        }
        /* The prefix is only a lookup optimization. Match every byte to EOT. */
        g_autofree uint8_t *full = g_malloc(k->length);
        if (job_rw(job, false, address, full, k->length, false) &&
            !memcmp(full, k->code, k->length)) {
            return k;
        }
    }
    return NULL;
}

typedef struct {
    float vue[32];
} BxtVertex;

typedef struct {
    BxtVertex a, b, c;
} BxtTriangle;

typedef struct {
    BxtImage dst, src[2];
    BxtTexture textures[2];
    const BxtKernel *vs, *ps;
    float vertex[512], pixel[512], viewport[6];
    int left, top, right, bottom;
    unsigned ps_setup, attributes, first_attr, slots[16];
    unsigned blend, src_rgb, dst_rgb, src_a, dst_a, cull;
    uint64_t fragments, changed, work;
    unsigned triangles, nan_triangles, nan_mask;
    bool normal_clip, parallel;
    GArray *batch;
    int x0, y0, x1, y1;
    unsigned row, step;
} BxtRaster;

static bool gen9_constants(GpuJob *job, bool pixel, uint64_t dynamic,
                           unsigned start, float *payload, unsigned *next)
{
    const uint32_t *c = pipeline_state(job, pixel ? 0x7817 : 0x7815, 11);
    if (!c || (c[1] >> 16) || c[2] || c[1] > 64-start) {
        return false;
    }
    AplGfx *s = job->s;
    uint64_t base = REG(0x20d8) & 16 ? 0 : dynamic;
    uint64_t addr = pair64(c+3) & ~31ULL;
    *next = start + c[1];
    return !c[1] || (addr < (1ULL << 48) &&
           job_rw(job, false, base + addr, payload + start*8, c[1]*32, false));
}

static bool gen9_sampler(GpuJob *job, BxtRaster *r, unsigned n, uint64_t dynamic)
{
    const uint32_t *p = pipeline_state(job, 0x782f, 2);
    uint32_t d[4];
    if (!p || !gen9_open_image(job, &r->src[n], 16+n) ||
        !gen9_dwords(job, dynamic + (p[1] & ~31u) + n*16, d, 4)) {
        return false;
    }
    BxtTexture *t = &r->textures[n];
    t->image = &r->src[n];
    t->wrap_s = (d[3] >> 6) & 7;
    t->wrap_t = (d[3] >> 3) & 7;
    unsigned min = (d[0] >> 14) & 7, mag = (d[0] >> 17) & 7;
    t->linear = min == 1;
    return min == mag && min <= 1 && t->wrap_s <= 2 && t->wrap_t <= 2 &&
           !(d[0] & 0x80300000) && !(d[3] & 0x600) &&
           t->image->surf.address != r->dst.surf.address;
}

static bool gen9_blend_factor(unsigned f)
{
    return f == 1 || f == 3 || f == 17 || f == 19;
}

static inline float gen9_factor(unsigned f, float a)
{
    return f == 1 ? 1 : f == 3 ? a : f == 17 ? 0 : 1 - a;
}

static inline void gen9_output(BxtRaster *r, int x, int y, const float *rgba)
{
    uint8_t *target = gen9_address(&r->dst, x, y);
    if (unlikely(!target)) {
        return;
    }
    bool rgb = r->dst.surf.fmt == BXT_RGBA8;
    unsigned channels = r->dst.surf.fmt == BXT_BGRX8 ? 3 : 4;
    float a = gen9_saturate(rgba[3]);
    float sf = gen9_factor(r->src_rgb, a), df = gen9_factor(r->dst_rgb, a);
    bool different = false;
    for (unsigned c = 0; c < channels; ++c) {
        if (r->blend & (1u << (c < 3 ? 2-c : 3))) {
            continue;
        }
        unsigned j = c < 3 && !rgb ? 2-c : c;
        float v = gen9_saturate(rgba[c]);
        if (c == 3) {
            sf = gen9_factor(r->src_a, a);
            df = gen9_factor(r->dst_a, a);
        }
        v = (v * sf) * 255.0f + df * target[j];
        uint8_t value = lrintf(MIN(255.0f, v));
        different |= target[j] != value;
        target[j] = value;
    }
    r->changed += different;
    /* Keep write-permission checks even if this pixel was unchanged. */
    if (r->dst.dirty) {
        r->dst.dirty[gen9_pixel(&r->dst.surf, x, y) >> 12] = 1;
    }
}

typedef struct {
    int32_t x, y;
    float inv_w;
    const BxtVertex *vertex;
} BxtScreen;

static inline int64_t gen9_edge(const BxtScreen *a, const BxtScreen *b, int x, int y)
{
    return (int64_t)(b->x - a->x)*(y - a->y) - (int64_t)(b->y - a->y)*(x - a->x);
}

static inline int gen9_inclusive(const BxtScreen *a, const BxtScreen *b)
{
    return (b->y < a->y || (b->y == a->y && b->x > a->x)) ? 0 : 1;
}

static bool gen9_raster(BxtRaster *r, const BxtVertex *aa, const BxtVertex *bb,
                        const BxtVertex *cc)
{
    BxtScreen p[3] = {{.vertex=aa}, {.vertex=bb}, {.vertex=cc}};
    BxtScreen *a = p, *b = p+1, *c = p+2;
    for (unsigned i = 0; i < 3; ++i) {
        const float *pos = p[i].vertex->vue + 4;
        if (!(pos[3] > 0)) {
            return true;
        }
        p[i].inv_w = 1.0f / pos[3];
        float x = pos[0] * p[i].inv_w * r->viewport[0] + r->viewport[3];
        float y = pos[1] * p[i].inv_w * r->viewport[1] + r->viewport[4];
        if (!(fabsf(x) < 65536 && fabsf(y) < 65536)) {
            return false;
        }
        p[i].x = lrintf(x * 256);
        p[i].y = lrintf(y * 256);
    }
    int64_t area = gen9_edge(a, b, c->x, c->y);
    if (!area || r->cull == 0 || (r->cull == 2 && area > 0) || (r->cull == 3 && area < 0)) {
        return true;
    }
    if (area < 0) {
        b = p+2;
        c = p+1;
    }
    int x0 = MAX(r->left, MIN(a->x, MIN(b->x, c->x)) >> 8);
    int y0 = MAX(r->top, MIN(a->y, MIN(b->y, c->y)) >> 8);
    int x1 = MIN(r->right, MAX(a->x, MAX(b->x, c->x)) >> 8);
    int y1 = MIN(r->bottom, MAX(a->y, MAX(b->y, c->y)) >> 8);
    if (x1 < x0 || y1 < y0) {
        return true;
    }
    r->work += (uint64_t)(x1-x0+1) * (y1-y0+1);
    if (r->work > 64 * MiB) {
        return false;
    }
    ++r->triangles;
    if (r->batch) {
        BxtTriangle t = {*aa, *bb, *cc};
        g_array_append_val(r->batch, t);
        r->x0 = MIN(r->x0, x0);
        r->y0 = MIN(r->y0, y0);
        r->x1 = MAX(r->x1, x1);
        r->y1 = MAX(r->y1, y1);
        return true;
    }
    for (unsigned i = 0; i < r->attributes; ++i) {
        for (unsigned channel = 0; channel < 4; ++channel) {
            unsigned j = r->first_attr + r->slots[i] * 4 + channel;
            float *coef = r->pixel + r->ps_setup + i*16 + channel*4;
            coef[3] = a->vertex->vue[j];
            coef[0] = b->vertex->vue[j] - coef[3];
            coef[1] = c->vertex->vue[j] - coef[3];
        }
    }
    const int ia = gen9_inclusive(b, c), ib = gen9_inclusive(c, a), ic = gen9_inclusive(a, b);
    unsigned step = r->step ? r->step : 1;
    if (step > 1) {
        y0 += (r->row + step - y0 % step) % step;
    }
    for (int y = y0; y <= y1; y += step) {
        int sub_y = y*256 + 128;
        int64_t ea = gen9_edge(b, c, x0*256+128, sub_y);
        int64_t eb = gen9_edge(c, a, x0*256+128, sub_y);
        int64_t ec = gen9_edge(a, b, x0*256+128, sub_y);
        for (int x = x0; x <= x1; ++x) {
            if (ea >= ia && eb >= ib && ec >= ic) {
                float wa = ea * a->inv_w, wb = eb * b->inv_w, wc = ec * c->inv_w;
                float norm = 1.0f / (wa + wb + wc);
                float lanes[4] = {0, 0, wb*norm, wc*norm};
                float rgba[4];
                r->ps->run(r->pixel, lanes, r->textures, rgba);
                gen9_output(r, x, y, rgba);
                ++r->fragments;
            }
            ea += (int64_t)(b->y - c->y)*256;
            eb += (int64_t)(c->y - a->y)*256;
            ec += (int64_t)(a->y - b->y)*256;
        }
    }
    return true;
}

static inline float gen9_distance(const BxtVertex *v, unsigned plane)
{
    return v->vue[7] + (plane & 1 ? -v->vue[4+plane/2] : v->vue[4+plane/2]);
}

static unsigned gen9_position_nan(const BxtVertex *v)
{
    unsigned mask = 0;
    for (unsigned i = 0; i < 4; ++i) {
        if (isnan(v->vue[4+i])) {
            mask |= 1u << i;
        }
    }
    return mask;
}

static bool gen9_clip(BxtRaster *r, const BxtVertex *a, const BxtVertex *b,
                      const BxtVertex *c)
{
    /* NORMAL clip rejects the primitive, not the rest of the strip. */
    if (r->nan_mask && (gen9_position_nan(a) | gen9_position_nan(b) | gen9_position_nan(c))) {
        r->nan_triangles++;
        return true;
    }
    BxtVertex poly[2][12];
    unsigned n = 3, at = 0;
    poly[0][0] = *a;
    poly[0][1] = *b;
    poly[0][2] = *c;
    for (unsigned plane = 0; plane < 6; ++plane) {
        BxtVertex *in = poly[at], *out = poly[at^1];
        unsigned count = 0;
        const BxtVertex *prev = in+n-1;
        float d0 = gen9_distance(prev, plane);
        for (unsigned i = 0; i < n; ++i) {
            float d1 = gen9_distance(in+i, plane);
            if ((d0 < 0) != (d1 < 0)) {
                if (count >= 12) {
                    return false;
                }
                float t = d0 / (d0 - d1);
                for (unsigned j = 4; j < 32; ++j) {
                    out[count].vue[j] = prev->vue[j] + t*(in[i].vue[j] - prev->vue[j]);
                }
                count++;
            }
            if (d1 >= 0) {
                if (count >= 12) {
                    return false;
                }
                out[count++] = in[i];
            }
            prev = in+i;
            d0 = d1;
        }
        n = count;
        if (n < 3) {
            return true;
        }
        at ^= 1;
    }
    for (unsigned i = 2; i < n; ++i) {
        if (!gen9_raster(r, poly[at], poly[at]+i-1, poly[at]+i)) {
            return false;
        }
    }
    return true;
}

typedef struct {
    unsigned pitch, length;
    uint8_t *data;
} BxtInput;

static bool gen9_vertex(BxtRaster *r, const BxtInput *streams, unsigned vertex,
                        const uint32_t *ve, const uint32_t *pack, unsigned n,
                        unsigned start, BxtVertex *out)
{
    float lanes[64] = {0};
    unsigned at = start;
    for (unsigned j = 1; j+1 < n; j += 2) {
        uint32_t entry = ve[j], ctrl = ve[j+1];
        unsigned offset = entry & 4095, fmt = (entry >> 16) & 511;
        unsigned components = fmt == 0 ? 4 : fmt == 64 ? 3 : fmt == 133 ? 2 :
                              fmt == 216 ? 1 : fmt == 245 || fmt == 199 ? 4 : 0;
        unsigned step = fmt == 245 || fmt == 199 ? 1 : 4;
        const BxtInput *buf = streams + (entry >> 26);
        unsigned begin = vertex*buf->pitch;
        if (!(entry & (1u << 25)) || !components || !buf->data ||
            begin + offset + components*step > buf->length) {
            return false;
        }
        const uint8_t *input = buf->data + begin;
        unsigned element = (j-1)/2;
        unsigned mask = (pack[1+element/8] >> (4*(element%8))) & 15;
        for (unsigned k = 0; k < 4; ++k) {
            if (!(mask & (1u << k))) {
                continue;
            }
            unsigned kind = (ctrl >> (28-k*4)) & 7;
            if (at >= 64) {
                return false;
            }
            if (kind == 1) {
                if (k >= components) {
                    return false;
                }
                lanes[at++] = step == 4 ? gen9_float(ldl_le_p(input + offset + k*4)) :
                    (float)input[offset+k] * (fmt == 199 ? 1.0f/255 : 1.0f);
            } else if (kind == 2 || kind == 3) {
                lanes[at++] = kind == 3;
            } else {
                return false;
            }
        }
    }
    if (at <= start || (r->vs->vectors & ((1ULL << start) - 1)) ||
        (at < 64 && (r->vs->vectors >> at))) {
        return false;
    }
    r->vs->run(r->vertex, lanes, NULL, out->vue);
    unsigned mask = gen9_position_nan(out);
    if (mask && r->normal_clip) {
        r->nan_mask |= mask;
        return true;
    }
    return isfinite(out->vue[4]) && isfinite(out->vue[5]) &&
           isfinite(out->vue[6]) && isfinite(out->vue[7]);
}

static bool gen9_draw_indexed(GpuJob *job, BxtRaster *r, const uint32_t *draw, unsigned start)
{
    const uint32_t *vb = pipeline_state(job, 0x7808, 5);
    const uint32_t *ve = pipeline_state(job, 0x7809, 3);
    const uint32_t *ib = pipeline_state(job, 0x780a, 5);
    const uint32_t *vf = pipeline_state(job, 0x780c, 2);
    const uint32_t *pack = pipeline_state(job, 0x7855, 5);
    if (!vb || !ve || !ib || !vf || !pack || !(vf[0] & 512) || (get_length(vb[0]) & 3) != 1 ||
        !pipeline_state(job, 0x7808, get_length(vb[0])) || !pipeline_state(job, 0x7809, get_length(ve[0])) ||
        get_length(ve[0]) > 33 || !(get_length(ve[0]) & 1) || start >= 64) {
        return false;
    }
    unsigned size = 1u << ((ib[1] >> 8) & 3);
    if (size > 4 ||
        (draw[2] + (uint64_t)draw[3])*size > ib[4] || draw[2] > 131072) {
        return false;
    }
    g_autofree uint8_t *indices = g_malloc(draw[2] * size);
    if (!job_rw(job, false, pair64(ib+2) + (uint64_t)draw[3]*size, indices, draw[2]*size, false)) {
        return false;
    }
    uint32_t lo = UINT32_MAX, hi = 0;
    g_autofree uint32_t *elements = g_new(uint32_t, draw[2]);
    for (unsigned i = 0; i < draw[2]; ++i) {
        const uint8_t *p = indices+i*size;
        uint32_t index = size == 1 ? *p : size == 2 ? lduw_le_p(p) : ldl_le_p(p);
        if ((vf[0] & 256) && index == vf[1]) {
            elements[i] = UINT32_MAX;
            continue;
        }
        int64_t pos = (int64_t)index + (int32_t)draw[6];
        if (pos < 0 || pos >= UINT32_MAX) {
            return false;
        }
        elements[i] = pos;
        lo = MIN(lo, elements[i]);
        hi = MAX(hi, elements[i]);
    }
    if (lo == UINT32_MAX) {
        return true;
    }
    unsigned count = hi-lo+1;
    if (count > 131072) {
        return false;
    }
    BxtInput streams[64] = {0};
    g_autoptr(GPtrArray) data = g_ptr_array_new_with_free_func(g_free);
    unsigned total = 0;
    for (unsigned i = 1; i < get_length(vb[0]); i += 4) {
        BxtInput *stream = &streams[vb[i] >> 26];
        stream->pitch = vb[i] & 4095;
        uint64_t begin = (uint64_t)lo * stream->pitch;
        uint64_t addr = pair64(vb+i+1);
        unsigned limit = vb[i+3];
        if (stream->data || !stream->pitch || begin >= limit || limit > 32*MiB ||
            addr > (1ULL << 48) - limit) {
            return false;
        }
        stream->length = MIN((uint64_t)count*stream->pitch, limit-begin);
        total += stream->length;
        if (total > 32*MiB) {
            return false;
        }
        stream->data = g_malloc(stream->length);
        g_ptr_array_add(data, stream->data);
        if (!job_rw(job, false, addr+begin, stream->data, stream->length, false)) {
            return false;
        }
    }
    g_autofree BxtVertex *vertices = g_new0(BxtVertex, count);
    g_autofree bool *valid = g_new0(bool, count);
    BxtVertex *a = NULL, *b = NULL;
    unsigned seen = 0;
    for (unsigned i = 0; i < draw[2]; ++i) {
        if (elements[i] == UINT32_MAX) {
            seen = 0;
            continue;
        }
        unsigned j = elements[i]-lo;
        BxtVertex *c = &vertices[j];
        if (!valid[j]) {
            if (!gen9_vertex(r, streams, j, ve, pack, get_length(ve[0]), start, c)) {
                return false;
            }
            valid[j] = true;
        }
        if (!seen) {
            a = c;
        } else if (seen == 1) {
            b = c;
        } else {
            bool odd = job->topology == 5 && (seen & 1);
            if (!gen9_clip(r, odd ? b : a, odd ? a : b, c)) {
                return false;
            }
            if (job->topology == 4) {
                seen = 0;
                continue;
            }
            if (job->topology == 5) {
                a = b;
            }
            b = c;
        }
        ++seen;
    }
    return true;
}

typedef struct {
    QemuThread thread;
    QemuSemaphore start, done;
    BxtRaster raster;
    const GArray *list;
    bool ok;
} BxtWorker;

struct BxtPool {
    BxtWorker workers[8];
};

static bool gen9_shade(BxtRaster *r, const GArray *list)
{
    for (unsigned i = 0; i < list->len; ++i) {
        const BxtTriangle *t = &g_array_index(list, BxtTriangle, i);
        if (!gen9_raster(r, &t->a, &t->b, &t->c)) {
            return false;
        }
    }
    return !r->dst.failed && !r->src[0].failed && !r->src[1].failed;
}

static void *gen9_worker(void *opaque)
{
    BxtWorker *w = opaque;
    for (;;) {
        qemu_sem_wait(&w->start);
        if (!w->list) {
            return NULL;
        }
        w->ok = gen9_shade(&w->raster, w->list);
        qemu_sem_post(&w->done);
    }
}

static void gen9_pool_close(AplGfx *s)
{
    if (!s->raster_pool) {
        return;
    }
    for (unsigned i = 1; i < s->raster_workers; ++i) {
        BxtWorker *w = &s->raster_pool->workers[i];
        w->list = NULL;
        qemu_sem_post(&w->start);
        qemu_thread_join(&w->thread);
        qemu_sem_destroy(&w->start);
        qemu_sem_destroy(&w->done);
    }
    g_clear_pointer(&s->raster_pool, g_free);
}

/* Gather through PPGTT under the BQL. An unused page may be absent, in
 * which case the original demand-loaded path decides if the draw is valid.
 * The destination is X-tiled, 128 pixels by eight rows per 4 KiB page. */
static bool gen9_gather(BxtRaster *r)
{
    for (unsigned i = 0; i < 2; ++i) {
        for (unsigned p = 0; p < r->src[i].count; ++p) {
            if (!gen9_stage(&r->src[i], p)) {
                return false;
            }
        }
    }
    for (int y = r->y0 & ~7; y <= r->y1; y += 8) {
        for (int x = r->x0 & ~127; x <= r->x1; x += 128) {
            unsigned p = gen9_pixel(&r->dst.surf, x, y) >> 12;
            if (p >= r->dst.count || !gen9_stage(&r->dst, p)) {
                return false;
            }
        }
    }
    return true;
}

/* Inspect only the active texels of an already staged, immutable page.
 * All supported wrap modes select texels inside this surface. */
static void gen9_check_uniform(BxtTexture *t)
{
    BxtImage *img = t->image;
    if (!img || img->count != 1 || !img->pages[0] || img->failed) {
        return;
    }
    const BxtSurface *s = &img->surf;
    const uint8_t *data = img->pages[0];
    for (unsigned y = 0; y < s->height; ++y) {
        for (unsigned x = 0; x < s->width; ++x) {
            unsigned off = gen9_pixel(s, x, y);
            if (off > s->size - s->cpp || memcmp(data, data + off, s->cpp)) {
                return;
            }
        }
    }
    /* Use the original channel conversion and alpha rules once per draw. */
    gen9_sample(t, 0.0f, 0.0f, t->uniform_rgba);
    t->uniform = !img->failed;
}

static bool gen9_shade_batch(AplGfx *s, BxtRaster *r, const GArray *list)
{
    uint64_t area = r->work;
    r->triangles = r->work = 0;
    r->batch = NULL;
    if (area < 65536 || r->src[0].surf.size + r->src[1].surf.size > 24 * area) {
        return gen9_shade(r, list);
    }
    unsigned pages = (r->x1/128 - r->x0/128 + 1) * (r->y1/8 - r->y0/8 + 1);
    if (pages > 2048 || pages * 64 > area) {
        return gen9_shade(r, list);
    }
    r->dst.dirty = g_new0(uint8_t, r->dst.count);
    if (!gen9_gather(r)) {
        return gen9_shade(r, list);
    }
    for (unsigned i = 0; i < 2; ++i) {
        gen9_check_uniform(&r->textures[i]);
    }
    if (!s->raster_pool) {
        s->raster_pool = g_new0(BxtPool, 1);
        for (unsigned i = 1; i < s->raster_workers; ++i) {
            BxtWorker *w = &s->raster_pool->workers[i];
            qemu_sem_init(&w->start, 0);
            qemu_sem_init(&w->done, 0);
            qemu_thread_create(&w->thread, "j285-gen9", gen9_worker, w, QEMU_THREAD_JOINABLE);
        }
    }

    /* A worker owns every Nth scanline for the entire draw. Each pixel
     * sees the submitted primitive order. No worker has a DMA handle. */
    BxtWorker *workers = s->raster_pool->workers;
    unsigned n = s->raster_workers;
    g_autofree uint8_t *dirty = g_malloc0_n(n, r->dst.count);
    for (unsigned i = 0; i < n; ++i) {
        BxtRaster *part = &workers[i].raster;
        *part = *r;
        part->dst.job = NULL;
        part->dst.dirty = dirty + i * r->dst.count;
        for (unsigned j = 0; j < 2; ++j) {
            part->src[j].job = NULL;
            part->textures[j].image = &part->src[j];
        }
        part->row = i;
        part->step = n;
        workers[i].list = list;
        if (i) {
            qemu_sem_post(&workers[i].start);
        }
    }
    workers[0].ok = gen9_shade(&workers[0].raster, list);
    bool ok = true;
    for (unsigned i = 0; i < n; ++i) {
        if (i) {
            qemu_sem_wait(&workers[i].done);
        }
        BxtRaster *part = &workers[i].raster;
        ok &= workers[i].ok && part->work == area && part->triangles == list->len;
        for (unsigned p = 0; p < r->dst.count; ++p) {
            r->dst.dirty[p] |= part->dst.dirty[p];
        }
        r->fragments += part->fragments;
        r->changed += part->changed;
    }
    r->work = area;
    r->triangles = list->len;
    r->parallel = ok;
    return ok;
}

static const char *gen9_submit(GpuJob *job, const uint32_t *draw, BxtRaster *r)
{
    const uint32_t *base = pipeline_state(job, 0x6101, 12);
    const uint32_t *vs = pipeline_state(job, 0x7810, 9);
    const uint32_t *ps = pipeline_state(job, 0x7820, 12);
    const uint32_t *sbe = pipeline_state(job, 0x781f, 6);
    const uint32_t *swiz = pipeline_state(job, 0x7851, 11);
    const uint32_t *vp = pipeline_state(job, 0x7821, 2);
    const uint32_t *sc = pipeline_state(job, 0x780f, 2);
    const uint32_t *blend = pipeline_state(job, 0x7824, 2);
    const uint32_t *ras = pipeline_state(job, 0x7850, 5);
    const uint32_t *z = pipeline_state(job, 0x784e, 4);
    const uint32_t *rect = pipeline_state(job, 0x7900, 4);
    const uint32_t *clip = pipeline_state(job, 0x7812, 4);
    r->normal_clip = clip && (clip[2] & 0x8000e000u) == 0x80000000u;
    if (job->engine || !base || !vs || !ps || !sbe || !swiz || !vp || !blend || !ras ||
        !z || !rect || rect[3] || draw[0] != 0x7b000005 || draw[1] != 256 ||
        draw[4] != 1 || draw[5] || (vs[7] & 5) != 5 || !(ps[6] & 1) || (ps[6] & 0x1c0)) {
        return "state";
    }
    if (z[1] & 15) {
        return "depth-stencil";
    }
    if (!gen9_open_image(job, &r->dst, 48) || r->dst.surf.cpp != 4) {
        return "render-target";
    }
    uint64_t instruction = pair64(base+10) & PAGE_MASK_48;
    uint64_t dynamic = pair64(base+6) & PAGE_MASK_48;
    r->vs = gen9_kernel(job, instruction + (pair64(vs+1) & ~63ULL), false);
    r->ps = gen9_kernel(job, instruction + (pair64(ps+1) & ~63ULL), true);
    if (!r->vs || !r->ps) {
        return r->vs ? "pixel-kernel" : "vertex-kernel";
    }
    unsigned next_v, next_p, first_v = (vs[6] >> 20) & 31, first_p = (ps[7] >> 16) & 127;
    /* A constant-color PS uses just the two header GRFs. The interpolated
     * variant receives two more registers of barycentric coordinates. */
    if (first_v != 2 || (first_p != 4 && (first_p != 2 || r->ps->vectors ||
                                          ((sbe[1] >> 22) & 63))) ||
        !gen9_constants(job, false, dynamic, first_v, r->vertex, &next_v) ||
        !gen9_constants(job, true, dynamic, first_p, r->pixel, &next_p) ||
        r->vs->scalar_end > next_v*8 || (r->ps->vectors & ~12ULL) || r->vs->samplers) {
        return "constants";
    }
    for (unsigned i = 0; i < 2; ++i) {
        if ((r->ps->samplers & (1u << i)) && !gen9_sampler(job, r, i, dynamic)) {
            return i ? "sampler1" : "sampler0";
        }
    }
    r->attributes = (sbe[1] >> 22) & 63;
    r->first_attr = ((sbe[1] >> 5) & 63)*8;
    r->ps_setup = next_p * 8;
    unsigned end = r->ps_setup + r->attributes*16;
    if (r->attributes > 16 || end > 512 || end < r->ps->scalar_end || sbe[2] || sbe[3]) {
        return "attributes";
    }
    for (unsigned i = 0; i < r->attributes; ++i) {
        unsigned slot = sbe[1] & (1u << 21) ? (swiz[1+i/2] >> ((i&1)*16)) & 65535 : i;
        if (slot > 7 || r->first_attr + slot*4 + 4 > 32) {
            return "swizzle";
        }
        r->slots[i] = slot;
    }
    uint32_t view[6], box[2], b[3];
    if (!gen9_dwords(job, dynamic + (vp[1] & ~63u), view, 6) ||
        !gen9_dwords(job, dynamic + (blend[1] & ~63u), b, 3)) {
        return "dynamic";
    }
    for (unsigned i = 0; i < 6; ++i) {
        r->viewport[i] = gen9_float(view[i]);
    }
    r->left = rect[1] & 65535;
    r->top = rect[1] >> 16;
    r->right = MIN(rect[2] & 65535, r->dst.surf.width - 1);
    r->bottom = MIN(rect[2] >> 16, r->dst.surf.height - 1);
    r->cull = (ras[1] >> 16) & 3;
    if (!(ras[1] & (1u << 21)) && r->cull >= 2) {
        r->cull ^= 1;
    }
    if (ras[1] & 2) {
        if (!sc || !gen9_dwords(job, dynamic + (sc[1] & ~31u), box, 2)) {
            return "scissor";
        }
        r->left = MAX(r->left, (int)(box[0] & 65535));
        r->top = MAX(r->top, (int)(box[0] >> 16));
        r->right = MIN(r->right, (int)(box[1] & 65535));
        r->bottom = MIN(r->bottom, (int)(box[1] >> 16));
    }
    r->blend = b[1];
    bool enabled = b[1] >> 31;
    r->src_rgb = enabled ? (b[1] >> 26) & 31 : 1;
    r->dst_rgb = enabled ? (b[1] >> 21) & 31 : 17;
    r->src_a = enabled ? (b[1] >> 13) & 31 : 1;
    r->dst_a = enabled ? (b[1] >> 8) & 31 : 17;
    if ((enabled && (b[1] & 0x1c00e0)) || (b[2] >> 31) ||
        !gen9_blend_factor(r->src_rgb) || !gen9_blend_factor(r->dst_rgb) ||
        !gen9_blend_factor(r->src_a) || !gen9_blend_factor(r->dst_a)) {
        return "blend";
    }
    g_autoptr(GArray) batch = NULL;
    if (job->s->raster_workers && r->dst.surf.tile == BXT_TILE_X &&
        draw[2] <= 8192 && r->src[0].surf.size + r->src[1].surf.size <= 8 * MiB) {
        batch = g_array_new(false, false, sizeof(BxtTriangle));
        r->batch = batch;
        r->x0 = r->y0 = INT_MAX;
    }
    if (!gen9_draw_indexed(job, r, draw, next_v)) {
        return "geometry";
    }
    if (batch && !gen9_shade_batch(job->s, r, batch)) {
        return "staged-raster";
    }
    return NULL;
}

static bool gen9_triangles(GpuJob *job, const uint32_t *draw)
{
    BxtRaster r = {0};
    AplGfx *s = job->s;
    bool profile = s->pipeline_trace && (s->raster_draws & 4095) < 256;
    int64_t start_us = profile ? g_get_monotonic_time() : 0;
    const char *reason = gen9_submit(job, draw, &r);
    int64_t end_us = profile ? g_get_monotonic_time() : 0;
    for (unsigned i = 0; i < 2; ++i) {
        if (!gen9_close_image(&r.src[i], false) && !reason) {
            reason = "texture-memory";
        }
    }
    if (!gen9_close_image(&r.dst, !reason && r.changed) && !reason) {
        reason = "target-memory";
    }
    if (!reason && r.parallel) {
        s->parallel_draws++;
        s->parallel_pixels += r.fragments;
    }
    if (profile) {
        fprintf(stderr, "APL cost draw=%" PRIu64 " ps=%08x tris=%u work=%" PRIu64
                " pixels=%" PRIu64 " changed=%" PRIu64 " tex_bytes=%u,%u"
                " render_us=%" PRId64 " close_us=%" PRId64
                " parallel_draws=%" PRIu64 " parallel_pixels=%" PRIu64 " uniform_mask=%u\n",
                s->raster_draws + 1, r.ps ? r.ps->crc : 0, r.triangles,
                r.work, r.fragments, r.changed, r.src[0].surf.size, r.src[1].surf.size,
                end_us - start_us, g_get_monotonic_time() - end_us,
                s->parallel_draws, s->parallel_pixels,
                (unsigned)r.textures[0].uniform | ((unsigned)r.textures[1].uniform << 1));
    }
    if (!reason) {
        s->raster_draws++;
        s->raster_fragments += r.fragments;
        s->raster_writes += r.changed;
        if (r.dst.surf.fmt == BXT_BGRX8 && r.dst.surf.tile == BXT_TILE_X &&
            r.dst.surf.width == 1920 && r.dst.surf.height == 720 && r.dst.surf.pitch == 7680) {
            job->render_target = r.dst.surf.address;
        }
    }
    if ((reason && s->unsupported < 8) || (s->pipeline_trace &&
        (r.nan_triangles || s->raster_draws <= 256 || !(s->raster_draws % 4096)))) {
        struct timespec now;
        clock_gettime(CLOCK_MONOTONIC, &now);
        fprintf(stderr, "APL EU %s #%" PRIu64 " us=%" PRIu64 " topo=%u n=%u"
                " vs=%08x ps=%08x dst=%" PRIx64 " format=%u tile=%u pitch=%u"
                " tris=%u fragments=%" PRIu64 " changes=%" PRIu64
                " total.fragments=%" PRIu64 " total.changes=%" PRIu64
                " nan_tris=%u nan_xyzw=%x start=%u cb0_absolute=%u\n",
                reason ? reason : "complete", s->raster_draws,
                (uint64_t)now.tv_sec * 1000000 + now.tv_nsec / 1000, job->topology,
                draw[2], r.vs ? r.vs->crc : 0, r.ps ? r.ps->crc : 0, r.dst.surf.address,
                r.dst.surf.fmt, r.dst.surf.tile, r.dst.surf.pitch, r.triangles,
                r.fragments, r.changed, s->raster_fragments, s->raster_writes,
                r.nan_triangles, r.nan_mask, draw[3], !!(REG(0x20d8) & 16));
    }
    return !reason;
}
#else
static void gen9_pool_close(AplGfx *s)
{
}

static bool gen9_triangles(GpuJob *job, const uint32_t *draw)
{
    if (job->s->unsupported < 4) {
        fprintf(stderr, "APL EU disabled, no private kernel cache in this build\n");
    }
    return false;
}
#endif
