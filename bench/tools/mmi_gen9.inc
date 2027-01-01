/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Restricted Broxton 3D pipeline. Fetch through the current PPGTT, decode
 * the submitted bindings and vertices, and update the actual render target.
 * Unsupported shader sequences and surface layouts remain pending. */
enum { BXT_RGBA8 = 199, BXT_BGRA8 = 192, BXT_BGRX8 = 233, BXT_RG8 = 262,
       BXT_R8 = 320, BXT_RGB8 = 403, GEN9_PS_TABLE = 0x10000 };
enum { BXT_LINEAR = 0, BXT_TILE_X = 2, BXT_TILE_Y = 3 };
typedef struct {
    uint64_t address, auxiliary;
    unsigned width, height, pitch, fmt, tile, cpp, size, channels;
    uint32_t clear[4];
} BxtSurface;

static bool gen9_dwords(GpuJob *job, uint64_t addr, uint32_t *dst, unsigned count)
{
    if (!job_rw(job, false, addr, dst, 4 * count, false)) {
        return false;
    }
    for (unsigned i = 0; i < count; ++i) {
        dst[i] = le32_to_cpu(dst[i]);
    }
    return true;
}

/* SHA-256 of a program in guest byte order. */
static bool gen9_program(const uint32_t *code, unsigned count, const char *digest)
{
    g_autoptr(GChecksum) sum = g_checksum_new(G_CHECKSUM_SHA256);
    for (unsigned i = 0; i < count; ++i) {
        uint32_t word = cpu_to_le32(code[i]);
        g_checksum_update(sum, (const guchar *)&word, sizeof(word));
    }
    return !strcmp(g_checksum_get_string(sum), digest);
}

static bool gen9_surface(GpuJob *job, uint64_t address, BxtSurface *s)
{
    uint32_t d[16];
    if (!gen9_dwords(job, address, d, 16) || (d[0] >> 29) != 1 ||
        (d[3] >> 21) || d[4] || d[5] || (d[6] && d[6] != 1) || (d[7] & (1u << 30))) {
        return false;
    }
    s->address = pair64(d + 8);
    s->auxiliary = d[6] == 1 ? pair64(d + 10) : 0;
    memcpy(s->clear, d+12, sizeof(s->clear));
    s->fmt = (d[0] >> 18) & 1023;
    s->tile = (d[0] >> 12) & 3;
    s->width = (d[2] & 16383) + 1;
    s->height = ((d[2] >> 16) & 16383) + 1;
    s->pitch = (d[3] & 0x3ffff) + 1;
    s->channels = (d[7] >> 16) & 4095;
    s->cpp = s->fmt == BXT_R8 ? 1 : s->fmt == BXT_RG8 ? 2 : s->fmt == BXT_RGB8 ? 3 : 4;
    unsigned align = s->tile == BXT_TILE_X ? 512 : s->tile == BXT_TILE_Y ? 128 : 1;
    unsigned rows = s->tile ? 4096 / align : 1;
    uint64_t size = (uint64_t)s->pitch * ROUND_UP(s->height, rows);
    /* Single-slice, 32 bpp CCS_D on Y0. Bound the covered control data
     * to one independent 4 KiB page. The software backend keeps the main
     * surface expanded and the corresponding tags in pass-through state. */
    if (d[6] && (s->fmt != BXT_RGBA8 || s->tile != BXT_TILE_Y ||
                 s->pitch > 4096 || s->height > 512 || !s->auxiliary ||
                 (s->auxiliary & 4095) || s->auxiliary >= (1ULL << 48) ||
                 (s->auxiliary < s->address+size && s->address < s->auxiliary+4096))) {
        return false;
    }
    if ((s->fmt != BXT_RGB8 && s->fmt != BXT_RGBA8 && s->fmt != BXT_BGRX8 &&
         s->fmt != BXT_BGRA8 && s->fmt != BXT_RG8 && s->fmt != BXT_R8) ||
        (s->channels != 0x977 && s->channels != 0x971) ||
        s->tile == 1 || s->pitch % align || s->pitch < s->width * s->cpp ||
        (s->tile && ((s->address & 4095) || s->cpp == 3)) ||
        size > 64 * MiB || s->address >= (1ULL << 48) - size) {
        return false;
    }
    s->size = size;
    return true;
}

static unsigned gen9_pixel(const BxtSurface *s, unsigned x, unsigned y)
{
    unsigned b = x * s->cpp;
    if (s->tile == BXT_TILE_X) {
        return (y & ~7u) * s->pitch + (b >> 9) * 4096 + (y & 7) * 512 + (b & 511);
    }
    if (s->tile == BXT_TILE_Y) {
        /* Y0 consists of eight 16-byte columns of 32 rows each. */
        return (y & ~31u) * s->pitch + (b >> 7) * 4096 +
               ((b >> 4) & 7) * 512 + (y & 31) * 16 + (b & 15);
    }
    return y * s->pitch + b;
}

static bool gen9_binding(GpuJob *job, unsigned bti, BxtSurface *s)
{
    const uint32_t *base = pipeline_state(job, 0x6101, 12);
    const uint32_t *pool = pipeline_state(job, 0x7919, 4);
    const uint32_t *edit = pipeline_state(job, 0x7847, 3);
    if (!base || !pool || !(pool[1] & 0x800) || !edit ||
        (edit[1] & 3) != 3 || !pipeline_state(job, 0x7847, get_length(edit[0]))) {
        return false;
    }
    const uint32_t *table = pipeline_state(job, GEN9_PS_TABLE, 256);
    if (bti < 256 && table && (table[bti] & 0x10000)) {
        uint64_t addr = (pair64(base + 4) & PAGE_MASK_48) + ((table[bti] & 65535) << 6);
        return gen9_surface(job, addr, s);
    }
    return false;
}

typedef struct {
    BxtSurface surf;
    GpuJob *job;
    uint8_t **pages;
    uint8_t *dirty;
    unsigned count;
    bool failed;
} BxtImage;

static bool gen9_open_image(GpuJob *job, BxtImage *image, unsigned bti)
{
    if (!gen9_binding(job, bti, &image->surf) || image->surf.cpp == 3 ||
        (image->surf.pitch & (image->surf.cpp - 1))) {
        return false;
    }
    image->job = job;
    image->count = DIV_ROUND_UP(image->surf.size, 4096);
    image->pages = g_new0(uint8_t *, image->count);
    return true;
}

static bool gen9_stage(BxtImage *image, unsigned page)
{
    assert(page < image->count);
    if (image->pages[page]) {
        return true;
    }
    if (!image->job) {
        return false;
    }
    unsigned start = page * 4096;
    uint8_t *data = g_malloc(4096);
    if (!job_rw(image->job, false, image->surf.address + start, data,
                MIN(4096u, image->surf.size - start), false)) {
        g_free(data);
        return false;
    }
    image->pages[page] = data;
    return true;
}

/* Lazy transaction per primitive. No partial commands are reported as
 * complete. Never map a device into the CPU rasterizer. */
static uint8_t *gen9_address(BxtImage *image, unsigned x, unsigned y)
{
    const BxtSurface *s = &image->surf;
    unsigned off = gen9_pixel(s, x, y);
    unsigned page = off >> 12;
    if (unlikely(page >= image->count || off > s->size - s->cpp)) {
        image->failed = true;
        return NULL;
    }
    if (unlikely(!image->pages[page]) && !gen9_stage(image, page)) {
        image->failed = true;
        return NULL;
    }
    return image->pages[page] + (off & 4095);
}

static bool gen9_close_image(BxtImage *image, bool commit)
{
    bool ok = !image->failed;
    /* X and Y0 targets are page aligned. Check every touched mapping before
     * writing the first tile, including tiles whose colors did not change. */
    if (ok && commit && image->surf.tile) {
        for (unsigned i = 0; i < image->count; ++i) {
            uint64_t page;
            if (image->pages[i] && (!image->dirty || image->dirty[i]) &&
                !ppgtt_page(image->job, image->surf.address + 4096 * i, true, &page)) {
                ok = false;
                break;
            }
        }
    }
    for (unsigned i = 0; i < image->count; ++i) {
        uint8_t *data = image->pages[i];
        if (data) {
            unsigned start = i * 4096;
            if (ok && commit && (!image->dirty || image->dirty[i])) {
                ok = job_rw(image->job, false, image->surf.address + start, data,
                            MIN(4096u, image->surf.size - start), true);
            }
            g_free(data);
        }
    }
    g_free(image->pages);
    g_free(image->dirty);
    return ok;
}

static float gen9_float(uint32_t bits)
{
    float f;
    memcpy(&f, &bits, sizeof(f));
    return f;
}

static bool gen9_ccs(GpuJob *job, const uint32_t *vb, const uint32_t *ve, uint32_t control)
{
    static const uint32_t layout[] = {
        0x78090005, 0x02000000, 0x22220000, 0x02000000,
        0x11110000, 0x02000000, 0x11110000
    };
    BxtSurface dst;
    uint32_t v[12];
    if (!job->s->gen9_eu || (vb[1] & 4095) != 16 || vb[4] < 48 ||
        memcmp(ve, layout, sizeof(layout)) || !gen9_binding(job, 0, &dst) ||
        !dst.auxiliary || !gen9_dwords(job, pair64(vb+2), v, 12)) {
        return false;
    }
    unsigned op = control & 0x1c0;
    bool clear = op == 0x100;
    unsigned width = ROUND_UP(dst.width, 128) / 64;
    unsigned height = ROUND_UP(dst.height, 64) / 32;
    if (!clear && op != 0xc0 && op != 0x40) {
        return false;
    }
    if (gen9_float(v[0]) != width || gen9_float(v[1]) != height ||
        gen9_float(v[4]) != 0 || gen9_float(v[5]) != height ||
        gen9_float(v[8]) != 0 || gen9_float(v[9]) != 0) {
        return false;
    }
    uint8_t tags[4096];
    if (!job_rw(job, false, dst.auxiliary, tags, sizeof(tags), false)) {
        return false;
    }
    if (clear) {
        uint8_t color[4];
        for (unsigned i = 0; i < 4; ++i) {
            float f = gen9_float(dst.clear[i]);
            if (!isfinite(f)) {
                return false;
            }
            color[i] = lrintf(255.0f * MIN(1.0f, MAX(0.0f, f)));
        }
        g_autofree uint8_t *image = g_malloc(dst.size);
        if (!job_rw(job, false, dst.address, image, dst.size, false)) {
            return false;
        }
        for (unsigned y = 0; y < dst.height; ++y) {
            for (unsigned x = 0; x < dst.width; ++x) {
                memcpy(image + gen9_pixel(&dst, x, y), color, 4);
            }
        }
        memset(tags, 0, sizeof(tags));
        if (!job_rw(job, false, dst.address, image, dst.size, true) ||
            !job_rw(job, false, dst.auxiliary, tags, sizeof(tags), true)) {
            return false;
        }
    } else {
        for (unsigned i = 0; i < sizeof(tags); ++i) {
            if (tags[i]) {
                return false;
            }
        }
    }
    if (job->s->pipeline_trace && job->s->ccs_ops < 16) {
        fprintf(stderr, "APL CCS_D %s %ux%u -> %ux%u addr=%" PRIx64 " aux=%" PRIx64 "\n",
                clear ? "clear" : "resolve", width, height, dst.width, dst.height,
                dst.address, dst.auxiliary);
    }
    job->s->ccs_ops++;
    return true;
}

static bool gen9_y0_copy(GpuJob *job, uint64_t dynamic, const BxtSurface *src,
                         unsigned left, unsigned top, uint32_t *crc)
{
    const uint32_t *sampler = pipeline_state(job, 0x782f, 2);
    const uint32_t *blend = pipeline_state(job, 0x7824, 2);
    const uint32_t *raster = pipeline_state(job, 0x7850, 5);
    const uint32_t *depth = pipeline_state(job, 0x784e, 4);
    static const uint32_t nearest[] = {0, 0, 0, 0x0007e092};
    static const uint32_t replace[] = {0x00780000, 0x04202100, 0x0000000b};
    uint32_t sample[4], color[3];
    BxtImage image = {0};
    if (!sampler || !blend || !(blend[1] & 1) || !raster || (raster[1] & 2) ||
        !depth || depth[1] || depth[2] || depth[3] ||
        !gen9_dwords(job, dynamic + (sampler[1] & ~31u), sample, 4) ||
        !gen9_dwords(job, dynamic + (blend[1] & ~63u), color, 3) ||
        memcmp(sample, nearest, sizeof(nearest)) || memcmp(color, replace, sizeof(replace)) ||
        !gen9_open_image(job, &image, 48)) {
        return false;
    }

    /* A Y0 column contains 16 consecutive bytes per row. Preserve all bytes
     * outside the submitted rectangle, including the final partial tile. */
    unsigned row_bytes = src->width * src->cpp, column_pixels = 16 / src->cpp;
    g_autofree uint8_t *row = g_malloc(row_bytes);
    for (unsigned y = 0; y < src->height; ++y) {
        if (!job_rw(job, false, src->address + y * src->pitch, row, row_bytes, false)) {
            gen9_close_image(&image, false);
            return false;
        }
        *crc = crc32(*crc, row, row_bytes);
        for (unsigned x = 0; x < src->width; ) {
            unsigned count = MIN(src->width - x, column_pixels - (left + x) % column_pixels);
            uint8_t *p = gen9_address(&image, left + x, top + y);
            if (!p) {
                gen9_close_image(&image, false);
                return false;
            }
            memcpy(p, row + x * src->cpp, count * src->cpp);
            x += count;
        }
    }
    return gen9_close_image(&image, true);
}

static bool gen9_rectangle(GpuJob *job, const uint32_t *draw)
{
    AplGfx *s = job->s;
    const uint32_t *base = pipeline_state(job, 0x6101, 12);
    const uint32_t *vb = pipeline_state(job, 0x7808, 5);
    const uint32_t *ve = pipeline_state(job, 0x7809, 7);
    const uint32_t *vs = pipeline_state(job, 0x7810, 9);
    const uint32_t *ps = pipeline_state(job, 0x7820, 12);
    const uint32_t *clip = pipeline_state(job, 0x7900, 4);
    if (job->engine || !base || !vb || !ve || !vs || !ps || !clip ||
        draw[0] != 0x7b000005 || draw[1] || draw[2] != 3 || draw[3] ||
        draw[4] != 1 || draw[5] || draw[6] || (vs[7] & 1) ||
        vb[0] != 0x78080003 || vb[1] >> 26 || clip[3]) {
        return false;
    }
    if (ps[6] & 0x1c0) {
        return gen9_ccs(job, vb, ve, ps[6]);
    }
    unsigned stride = vb[1] & 4095;
    if ((stride != 24 && stride != 32) || vb[4] < 3 * stride) {
        return false;
    }
    uint32_t verts[24], code[25];
    uint64_t kernel = (pair64(base + 10) & PAGE_MASK_48) + (pair64(ps + 1) & ~63ULL);
    if (!gen9_dwords(job, pair64(vb + 2), verts, 3 * stride / 4) ||
        !gen9_dwords(job, kernel, code, 8)) {
        return false;
    }
    unsigned step = stride / 4;
    unsigned xy[3][2];
    for (unsigned i = 0; i < 3; i++) {
        for (unsigned j = 0; j < 2; j++) {
            float v = gen9_float(verts[i * step + j]);
            if (!(v >= 0 && v <= 16384) || v != (unsigned)v) {
                return false;
            }
            xy[i][j] = v;
        }
    }
    unsigned x0 = xy[2][0], y0 = xy[2][1], x1 = xy[0][0], y1 = xy[0][1];
    if (x1 <= x0 || y1 <= y0 || xy[1][0] != x0 || xy[1][1] != y1 ||
        x0 < (clip[1] & 65535) || y0 < (clip[1] >> 16) ||
        x1-1 > (clip[2] & 65535) || y1-1 > (clip[2] >> 16)) {
        return false;
    }
    BxtSurface dst, src;
    uint8_t rgba[4] = {0, 0, 0, 255};
    g_autofree uint8_t *input = NULL;
    uint32_t source_crc = 0;
    /* SIMD16 replicated data. A MOV from the flat color payload into the
     * final message registers followed by a single SENDC to the RT. The guest
     * submits the program. This source only recognizes its digest. */
    static const char fill[] =
        "b892c616e9a58dea8784f8ae70e44537ac1f81cb7d298db4b761e44e49b0d6af";
    static const uint32_t fill_ve[] = {0x78090007,0x02000000,0x22220000,0x02000000,
        0x11110000,0x02000000,0x11110000,0x02000010,0x11110000};
    static const uint32_t copy_ve[] = {0x78090005,0x02000000,0x22220000,
        0x02850000,0x11230000,0x02000008,0x11110000};
    if (stride == 32 && gen9_program(code, 8, fill) && pipeline_state(job, 0x7809, 9) &&
        !memcmp(ve, fill_ve, sizeof(fill_ve)) && gen9_binding(job, 0, &dst)) {
        for (unsigned i = 0; i < 4; ++i) {
            float v = gen9_float(verts[4+i]);
            if (!isfinite(v) || verts[4+i] != verts[step+4+i] ||
                verts[4+i] != verts[step*2+4+i]) {
                return false;
            }
            rgba[i] = (uint8_t)lrintf(255.0f * MIN(1.0f, MAX(0.0f, v)));
        }
        if (dst.fmt == BXT_BGRX8 || dst.fmt == BXT_BGRA8) {
            uint8_t r = rgba[0];
            rgba[0] = rgba[2];
            rgba[2] = r;
            if (dst.fmt == BXT_BGRX8) {
                rgba[3] = 255;
            }
        }
    } else {
        /* PLN of the normalized 1:1 source coordinates, followed by sampler
         * read BTI 0x10 and direct write BTI 0x30. Restrict the acceleration
         * to the exact observed instructions and bypassed vertex stage. */
        static const char copy[] =
            "75c93be1f168c479baf2e81f4e033deddeda18ca82bcd8176b9d0ff18a473839";
        uint32_t sample[26];
        if (stride != 24 || memcmp(ve, copy_ve, sizeof(copy_ve)) ||
            !gen9_dwords(job, kernel, sample, G_N_ELEMENTS(sample)) ||
            !gen9_program(sample, G_N_ELEMENTS(sample), copy) || !gen9_binding(job, 16, &src) ||
            !gen9_binding(job, 48, &dst) ||
            src.width != x1 - x0 || src.height != y1 - y0 ||
            gen9_float(verts[2]) != 1 || gen9_float(verts[3]) != 1 ||
            gen9_float(verts[step+2]) != 0 || gen9_float(verts[step+3]) != 1 ||
            gen9_float(verts[2*step+2]) != 0 || gen9_float(verts[2*step+3]) != 0) {
            return false;
        }
        if (src.fmt == dst.fmt && (src.fmt == BXT_R8 || src.fmt == BXT_RGBA8)) {
            if (src.tile != BXT_LINEAR || dst.tile != BXT_TILE_Y ||
                src.auxiliary || dst.auxiliary ||
                src.channels != 0x977 || dst.channels != 0x977 ||
                x1 > dst.width || y1 > dst.height ||
                (src.address < dst.address + dst.size && dst.address < src.address + src.size) ||
                !gen9_y0_copy(job, pair64(base + 6) & PAGE_MASK_48, &src,
                              x0, y0, &source_crc)) {
                return false;
            }
            ++s->rect_copies;
            if (s->pipeline_trace && s->rect_copies <= 128) {
                fprintf(stderr, "APL RECT %s #%u %u,%u-%u,%u dst=%" PRIx64
                        " src.crc32=%08x\n", src.fmt == BXT_R8 ? "R8" : "RGBA8",
                        s->rect_copies, x0, y0, x1, y1,
                        dst.address, source_crc);
            }
            return true;
        }
        if (src.fmt != BXT_RGB8 || dst.fmt != BXT_RGBA8 || x0 || y0) {
            return false;
        }
        input = g_malloc(src.size);
        if (!job_rw(job, false, src.address, input, src.size, false)) {
            return false;
        }
    }
    if (dst.cpp != 4 || x1 > dst.width || y1 > dst.height) {
        return false;
    }
    g_autofree uint8_t *image = g_malloc(dst.size);
    if (!job_rw(job, false, dst.address, image, dst.size, false)) {
        return false;
    }
    for (unsigned y = y0; y < y1; y++) {
        if (input) {
            source_crc = crc32(source_crc, input + y * src.pitch, src.width * 3);
        }
        for (unsigned x = x0; x < x1; x++) {
            if (input) {
                memcpy(rgba, input + gen9_pixel(&src, x, y), 3);
            }
            memcpy(image + gen9_pixel(&dst, x, y), rgba, 4);
        }
    }
    if (!job_rw(job, false, dst.address, image, dst.size, true)) {
        return false;
    }
    unsigned n = input ? ++s->rect_copies : ++s->rect_fills;
    if (s->pipeline_trace && n <= 24) {
        fprintf(stderr, "APL RECT %s #%u %u,%u-%u,%u format=%u tile=%u pitch=%u"
                " dst=%" PRIx64 " src.crc32=%08x rgba=%02x%02x%02x%02x\n",
                input ? "copy" : "fill", n, x0, y0, x1, y1,
                dst.fmt, dst.tile, dst.pitch, dst.address, source_crc,
                rgba[0], rgba[1], rgba[2], rgba[3]);
    }
    return true;
}
