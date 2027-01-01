/* Small software renderer for the synthetic cameras, SIMULATED pictures only.
 *
 * mesh_draw()  z-buffered triangles with mipmapped, anisotropic texture lookups on one pinhole face
 * lens_map()   resamples one or more faces through a lens table, four taps per pixel
 * blend_map()  the same with two weighted layers, for the stitched bird view
 * stroke(), fill()  antialiased overlay lines and polygons on a BGRX picture
 *
 * Pixels are 0x00RRGGBB in memory order B G R X. Rows are shared among OpenMP threads.
 */
#include <math.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

typedef struct { const uint32_t *texels; int32_t bits, levels; } Texture;  /* square, mip chain, A = opacity */
typedef struct { float view[12], fx, fy, cx, cy; int32_t w, h; float fog, sun; uint8_t mist[4], sky[4]; } Face;
typedef struct { float x, y, z, a[5]; } Vertex;                             /* a: u v r g b */
typedef struct { float ax, ay, bx, by, cx, cy, w[3], a[5][3]; int32_t texture, blend, top, bottom; } Setup;

#define NEAR 0.03f
#define BAND 32

static int setup(Setup *s, const Vertex *a, const Vertex *b, const Vertex *c, int texture, int blend, const Face *f)
{
    const Vertex *v[3] = {a, b, c};
    float x[3], y[3], q[3];
    for (int i = 0; i < 3; i++) {
        q[i] = 1 / v[i]->z;
        x[i] = f->cx + f->fx * v[i]->x * q[i];
        y[i] = f->cy + f->fy * v[i]->y * q[i];
    }
    float area = (x[1] - x[0]) * (y[2] - y[0]) - (x[2] - x[0]) * (y[1] - y[0]);
    if (fabsf(area) < 1e-6f)
        return 0;
    float low = fminf(y[0], fminf(y[1], y[2])), high = fmaxf(y[0], fmaxf(y[1], y[2]));
    float left = fminf(x[0], fminf(x[1], x[2])), right = fmaxf(x[0], fmaxf(x[1], x[2]));
    if (high < 0 || low > f->h || right < 0 || left > f->w)
        return 0;
    s->top = low < 0 ? 0 : (int)low;
    s->bottom = high >= f->h ? f->h - 1 : (int)high;
    s->ax = x[0]; s->ay = y[0]; s->bx = x[1]; s->by = y[1]; s->cx = x[2]; s->cy = y[2];
    /* Every value over z is linear on the screen: value = p[0] + p[1] x + p[2] y */
    for (int k = -1; k < 5; k++) {
        float t[3], *p = k < 0 ? s->w : s->a[k];
        for (int i = 0; i < 3; i++)
            t[i] = k < 0 ? q[i] : v[i]->a[k] * q[i];
        p[1] = ((t[1] - t[0]) * (y[2] - y[0]) - (t[2] - t[0]) * (y[1] - y[0])) / area;
        p[2] = ((t[2] - t[0]) * (x[1] - x[0]) - (t[1] - t[0]) * (x[2] - x[0])) / area;
        p[0] = t[0] - p[1] * x[0] - p[2] * y[0];
    }
    s->texture = texture;
    s->blend = blend;
    return 1;
}

static inline void texel(const Texture *t, int level, float u, float v, float *out, float weight)
{
    int bits = t->bits - level, size = 1 << bits, mask = size - 1;
    const uint32_t *base = t->texels + (((1u << 2 * t->bits) - (1u << 2 * bits)) / 3 * 4);
    float x = u * size - .5f, y = v * size - .5f, fx = floorf(x), fy = floorf(y);
    int ix = (int)fx, iy = (int)fy;
    fx = x - fx; fy = y - fy;
    float w[4] = {(1 - fx) * (1 - fy), fx * (1 - fy), (1 - fx) * fy, fx * fy};
    uint32_t p[4] = {base[(iy & mask) << bits | (ix & mask)], base[(iy & mask) << bits | ((ix + 1) & mask)],
                     base[((iy + 1) & mask) << bits | (ix & mask)], base[((iy + 1) & mask) << bits | ((ix + 1) & mask)]};
    for (int i = 0; i < 4; i++) {
        out[0] += weight * w[i] * (p[i] & 255);
        out[1] += weight * w[i] * (p[i] >> 8 & 255);
        out[2] += weight * w[i] * (p[i] >> 16 & 255);
        out[3] += weight * w[i] * (p[i] >> 24);
    }
}

static inline float edge_x(float ax, float ay, float bx, float by, float y)
{
    return ax + (bx - ax) * (y - ay) / (by - ay);
}

static void paint(const Setup *s, const Face *f, const Texture *textures, uint32_t *out, float *depth, int from, int to)
{
    int top = s->top < from ? from : s->top, bottom = s->bottom >= to ? to - 1 : s->bottom;
    const float e[3][4] = {{s->ax, s->ay, s->bx, s->by}, {s->bx, s->by, s->cx, s->cy}, {s->cx, s->cy, s->ax, s->ay}};
    for (int row = top; row <= bottom; row++) {
        float y = row + .5f, left = 1e9f, right = -1e9f;
        for (int i = 0; i < 3; i++)
            if ((e[i][1] <= y) != (e[i][3] <= y)) {
                float x = edge_x(e[i][0], e[i][1], e[i][2], e[i][3], y);
                left = fminf(left, x); right = fmaxf(right, x);
            }
        if (left > right)
            continue;
        int x0 = left < .5f ? 0 : (int)ceilf(left - .5f), x1 = right > f->w ? f->w : (int)ceilf(right - .5f);
        float *z = depth + (size_t)row * f->w;
        uint32_t *line = out + (size_t)row * f->w;
        int level = 0, probes = 1;
        float su = 0, sv = 0;
        const Texture *t = s->texture >= 0 ? textures + s->texture : NULL;
        for (int x = x0; x < x1; x++) {
            float px = x + .5f, q = s->w[0] + s->w[1] * px + s->w[2] * y;
            if (s->blend ? q * 1.002f < z[x] : q <= z[x])
                continue;
            float d = 1 / q, a[5];
            for (int k = 0; k < 5; k++)
                a[k] = (s->a[k][0] + s->a[k][1] * px + s->a[k][2] * y) * d;
            float colour[4] = {255, 255, 255, 255};
            if (t) {
                if (((x - x0) & 7) == 0) {
                    float size = (float)(1 << t->bits);
                    float ux = (s->a[0][1] - a[0] * s->w[1]) * d * size, uy = (s->a[0][2] - a[0] * s->w[2]) * d * size;
                    float vx = (s->a[1][1] - a[1] * s->w[1]) * d * size, vy = (s->a[1][2] - a[1] * s->w[2]) * d * size;
                    float lx = sqrtf(ux * ux + vx * vx), ly = sqrtf(uy * uy + vy * vy);
                    float major = fmaxf(lx, ly), minor = fmaxf(fminf(lx, ly), 1e-3f);
                    probes = (int)fminf(ceilf(major / minor), 8);
                    if (probes < 1)
                        probes = 1;
                    float lod = log2f(fmaxf(major / probes, 1));
                    level = (int)(lod + .5f);
                    if (level > t->levels - 1)
                        level = t->levels - 1;
                    su = (lx > ly ? ux : uy) / size / probes;
                    sv = (lx > ly ? vx : vy) / size / probes;
                }
                colour[0] = colour[1] = colour[2] = colour[3] = 0;
                for (int i = 0; i < probes; i++) {
                    float o = i - (probes - 1) * .5f;
                    texel(t, level, a[0] + su * o, a[1] + sv * o, colour, 1.0f / probes);
                }
            }
            float b = colour[0] * a[4], g = colour[1] * a[3], r = colour[2] * a[2];
            if (f->fog > 0) {
                float haze = 1 - expf(-d * f->fog);
                b += (f->mist[0] - b) * haze; g += (f->mist[1] - g) * haze; r += (f->mist[2] - r) * haze;
            }
            if (s->blend) {
                float alpha = colour[3] / 255;
                uint32_t under = line[x];
                b = (under & 255) + (b - (under & 255)) * alpha;
                g = (under >> 8 & 255) + (g - (under >> 8 & 255)) * alpha;
                r = (under >> 16 & 255) + (r - (under >> 16 & 255)) * alpha;
            } else {
                z[x] = q;
            }
            b = fminf(fmaxf(b, 0), 255); g = fminf(fmaxf(g, 0), 255); r = fminf(fmaxf(r, 0), 255);
            line[x] = (uint32_t)b | (uint32_t)g << 8 | (uint32_t)r << 16;
        }
    }
}

/* vertices: x y z u v r g b in world metres. triangles: a b c texture, texture -1 plain, +65536 blended. */
int mesh_draw(const float *vertices, int count, const int32_t *triangles, int many, const Texture *textures,
              const Face *f, uint32_t *out, float *depth)
{
    Vertex *v = malloc(sizeof(Vertex) * (size_t)count);
    Setup *s = malloc(sizeof(Setup) * 2 * (size_t)many);
    int used = 0;
    const float *m = f->view;
    if (!v || !s) {
        free(v); free(s);
        return -1;
    }
    for (int i = 0; i < count; i++) {
        const float *p = vertices + 8 * (size_t)i;
        v[i].x = m[0] * p[0] + m[1] * p[1] + m[2] * p[2] + m[3];
        v[i].y = m[4] * p[0] + m[5] * p[1] + m[6] * p[2] + m[7];
        v[i].z = m[8] * p[0] + m[9] * p[1] + m[10] * p[2] + m[11];
        memcpy(v[i].a, p + 3, sizeof(v[i].a));
    }
    for (int pass = 0; pass < 2; pass++)
        for (int i = 0; i < many; i++) {
            const int32_t *t = triangles + 4 * (size_t)i;
            int blend = t[3] >= 65536, n = 0;
            if (blend != pass)
                continue;
            Vertex poly[4];
            for (int k = 0; k < 3; k++) {
                const Vertex *a = v + t[k], *b = v + t[(k + 1) % 3];
                if (a->z >= NEAR)
                    poly[n++] = *a;
                if ((a->z >= NEAR) != (b->z >= NEAR)) {
                    float w = (NEAR - a->z) / (b->z - a->z);
                    Vertex *c = poly + n++;
                    c->x = a->x + (b->x - a->x) * w; c->y = a->y + (b->y - a->y) * w; c->z = NEAR;
                    for (int j = 0; j < 5; j++)
                        c->a[j] = a->a[j] + (b->a[j] - a->a[j]) * w;
                }
            }
            for (int k = 2; k < n; k++)
                used += setup(s + used, poly, poly + k - 1, poly + k, blend ? t[3] - 65536 : t[3], blend, f);
        }
    /* The third row of the view tells how high a pixel looks, for the sky. */
    float ux = m[2], uy = m[6], uz = m[10];
#pragma omp parallel for schedule(dynamic)
    for (int band = 0; band < (f->h + BAND - 1) / BAND; band++) {
        int from = band * BAND, to = from + BAND > f->h ? f->h : from + BAND;
        for (int row = from; row < to; row++)
            for (int x = 0; x < f->w; x++) {
                float dx = (x + .5f - f->cx) / f->fx, dy = (row + .5f - f->cy) / f->fy;
                float up = (ux * dx + uy * dy + uz) / sqrtf(dx * dx + dy * dy + 1);
                float k = sqrtf(fminf(fmaxf(up * 1.6f, 0), 1));
                uint32_t c = 0;
                for (int i = 0; i < 3; i++)
                    c |= (uint32_t)(f->mist[i] + (f->sky[i] - f->mist[i]) * k) << 8 * i;
                out[(size_t)row * f->w + x] = c;
                depth[(size_t)row * f->w + x] = 0;
            }
        for (int i = 0; i < used; i++)
            if (s[i].bottom >= from && s[i].top < to)
                paint(s + i, f, textures, out, depth, from, to);
    }
    free(v);
    free(s);
    return used;
}

/* Average of four taps per pixel. A negative index is black. */
void lens_map(const uint32_t *source, const int32_t *table, const uint8_t *gain, int count, uint32_t *out)
{
#pragma omp parallel for schedule(static)
    for (int i = 0; i < count; i++) {
        const int32_t *t = table + 4 * (size_t)i;
        if (t[0] < 0) {
            out[i] = 0;
            continue;
        }
        uint32_t a = source[t[0]], b = source[t[1]], c = source[t[2]], d = source[t[3]];
        uint32_t rb = ((a & 0xff00ff) + (b & 0xff00ff) + (c & 0xff00ff) + (d & 0xff00ff)) >> 2 & 0xff00ff;
        uint32_t g = (((a >> 8 & 255) + (b >> 8 & 255) + (c >> 8 & 255) + (d >> 8 & 255)) >> 2);
        uint32_t w = gain[i];
        out[i] = (rb * w >> 8 & 0xff00ff) | (g * w >> 8 & 255) << 8;
    }
}

/* Two layers with an 8 bit weight of the first one. */
void blend_map(const uint32_t *source, const int32_t *table, const uint8_t *weight, int count, uint32_t *out)
{
#pragma omp parallel for schedule(static)
    for (int i = 0; i < count; i++) {
        const int32_t *t = table + 8 * (size_t)i;
        float sum[3] = {0, 0, 0};
        for (int layer = 0; layer < 2; layer++) {
            float w = (layer ? 255 - weight[i] : weight[i]) / 1020.0f;
            if (w <= 0 || t[4 * layer] < 0)
                continue;
            for (int k = 0; k < 4; k++) {
                uint32_t p = source[t[4 * layer + k]];
                sum[0] += w * (p & 255); sum[1] += w * (p >> 8 & 255); sum[2] += w * (p >> 16 & 255);
            }
        }
        out[i] = (uint32_t)sum[0] | (uint32_t)sum[1] << 8 | (uint32_t)sum[2] << 16;
    }
}

static void compose(uint32_t *out, int w, const float *cover, int x0, int y0, int x1, int y1, uint32_t colour, float alpha)
{
    for (int y = y0; y < y1; y++)
        for (int x = x0; x < x1; x++) {
            float a = cover[(size_t)(y - y0) * (x1 - x0) + x - x0] * alpha;
            if (a <= 0)
                continue;
            uint32_t p = out[(size_t)y * w + x], r = 0;
            for (int k = 0; k < 24; k += 8) {
                float under = p >> k & 255, over = colour >> k & 255;
                r |= (uint32_t)(under + (over - under) * a + .5f) << k;
            }
            out[(size_t)y * w + x] = r;
        }
}

static int box(const float *p, int n, float margin, int w, int h, int *b)
{
    float x0 = 1e9f, y0 = 1e9f, x1 = -1e9f, y1 = -1e9f;
    for (int i = 0; i < n; i++) {
        if (!isfinite(p[2 * i]) || !isfinite(p[2 * i + 1]))
            return 0;
        x0 = fminf(x0, p[2 * i]); x1 = fmaxf(x1, p[2 * i]);
        y0 = fminf(y0, p[2 * i + 1]); y1 = fmaxf(y1, p[2 * i + 1]);
    }
    b[0] = (int)fmaxf(0, floorf(x0 - margin)); b[1] = (int)fmaxf(0, floorf(y0 - margin));
    b[2] = (int)fminf(w, ceilf(x1 + margin)); b[3] = (int)fminf(h, ceilf(y1 + margin));
    return b[0] < b[2] && b[1] < b[3];
}

void stroke(uint32_t *out, int w, int h, const float *p, int n, float half, uint32_t colour, float alpha)
{
    int b[4];
    if (n < 2 || !box(p, n, half + 1, w, h, b))
        return;
    int bw = b[2] - b[0];
    float *cover = calloc((size_t)bw * (b[3] - b[1]), sizeof(float));
    for (int i = 0; cover && i + 1 < n; i++) {
        int c[4];
        if (!box(p + 2 * i, 2, half + 1, w, h, c))
            continue;
        float ax = p[2 * i], ay = p[2 * i + 1], dx = p[2 * i + 2] - ax, dy = p[2 * i + 3] - ay, l = dx * dx + dy * dy;
        for (int y = c[1]; y < c[3]; y++)
            for (int x = c[0]; x < c[2]; x++) {
                float px = x + .5f - ax, py = y + .5f - ay;
                float t = l > 0 ? fminf(fmaxf((px * dx + py * dy) / l, 0), 1) : 0;
                float ex = px - t * dx, ey = py - t * dy;
                float a = fminf(half + .5f - sqrtf(ex * ex + ey * ey), 1), *q = cover + (size_t)(y - b[1]) * bw + x - b[0];
                if (a > *q)
                    *q = a;
            }
    }
    if (cover)
        compose(out, w, cover, b[0], b[1], b[2], b[3], colour, alpha);
    free(cover);
}

/* Even-odd polygon, four sample rows per pixel and exact horizontal cover. */
void fill(uint32_t *out, int w, int h, const float *p, int n, uint32_t colour, float alpha)
{
    int b[4];
    if (n < 3 || n > 512 || !box(p, n, 1, w, h, b))
        return;
    int bw = b[2] - b[0];
    float *cover = calloc((size_t)bw * (b[3] - b[1]), sizeof(float)), hit[512];
    for (int line = 0; cover && line < 4 * (b[3] - b[1]); line++) {
        float y = b[1] + (line + .5f) / 4;
        int hits = 0;
        for (int i = 0; i < n; i++) {
            const float *a = p + 2 * i, *c = p + 2 * ((i + 1) % n);
            if ((a[1] <= y) != (c[1] <= y)) {
                float x = edge_x(a[0], a[1], c[0], c[1], y);
                int k = hits++;
                for (; k && hit[k - 1] > x; k--)
                    hit[k] = hit[k - 1];
                hit[k] = x;
            }
        }
        float *q = cover + (size_t)(line / 4) * bw;
        for (int i = 0; i + 1 < hits; i += 2) {
            float l = fmaxf(hit[i], b[0]) - b[0], r = fminf(hit[i + 1], b[2]) - b[0];
            for (int x = (int)l; x < r && x < bw; x++)
                q[x] += .25f * fmaxf(0, fminf(r, x + 1) - fmaxf(l, x));
        }
    }
    if (cover)
        compose(out, w, cover, b[0], b[1], b[2], b[3], colour, alpha);
    free(cover);
}

/* Bilinear copy of a BGRX picture into a rectangle of another one, for the fixed canvases of the displays. */
void place(const uint32_t *source, int sw, int sh, float x0, float y0, float x1, float y1,
           uint32_t *out, int stride, int left, int top, int w, int h)
{
    float sx = (x1 - x0) / w, sy = (y1 - y0) / h;
    /* A cockpit tile is smaller than the cost of waking a large worker pool. */
#pragma omp parallel for schedule(static) if (w * h >= 262144)
    for (int y = 0; y < h; y++) {
        float v = fminf(fmaxf(y0 + (y + .5f) * sy - .5f, 0), sh - 1.001f);
        int iy = (int)v, fy = (int)((v - iy) * 256);
        const uint32_t *a = source + (size_t)iy * sw, *b = a + sw;
        uint32_t *line = out + (size_t)(top + y) * stride + left;
        for (int x = 0; x < w; x++) {
            float u = fminf(fmaxf(x0 + (x + .5f) * sx - .5f, 0), sw - 1.001f);
            int ix = (int)u, fx = (int)((u - ix) * 256);
            uint32_t w11 = fx * fy >> 8, w10 = fy - w11, w01 = fx - w11, w00 = 256 - w11 - w10 - w01;
            uint32_t rb = (a[ix] & 0xff00ff) * w00 + (a[ix + 1] & 0xff00ff) * w01 + (b[ix] & 0xff00ff) * w10
                          + (b[ix + 1] & 0xff00ff) * w11;
            uint32_t g = (a[ix] >> 8 & 255) * w00 + (a[ix + 1] >> 8 & 255) * w01 + (b[ix] >> 8 & 255) * w10
                         + (b[ix + 1] >> 8 & 255) * w11;
            line[x] = (rb >> 8 & 0xff00ff) | (g >> 8 & 255) << 8;
        }
    }
}
