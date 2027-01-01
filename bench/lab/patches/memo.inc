/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Memoize only proven identity transformations on fully staged draw inputs.
 * The BQL still owns all translations, memory accesses, completion and IRQs.
 * No frame, title, scene, CRC or guest address selects a cached outcome. */
typedef struct {
    BxtRaster state;
    uint64_t area;
    unsigned triangles, fp_control;
} LabDraw;

typedef struct {
    LabDraw key;
    uint8_t *input;
    size_t size;
    uint64_t last, fragments;
} LabMemoEntry;

typedef struct {
    LabMemoEntry slots[128];
    size_t used;
    uint64_t tests, hits, fragments, stores;
} LabMemo;

static void lab_memo_free(LabMemo *cache)
{
    for (unsigned i = 0; i < ARRAY_SIZE(cache->slots); i++) {
        g_free(cache->slots[i].input);
    }
    g_free(cache);
}

static LabDraw lab_draw_key(const BxtRaster *r, uint64_t area, unsigned count)
{
    LabDraw key = { .state = *r, .area = area, .triangles = count };
    /* No staged shader can see a guest address. Keep all format, wrap, blend,
     * bounds and constant values. Discard only the transient DMA identities. */
    BxtImage *images[] = { &key.state.dst, &key.state.src[0], &key.state.src[1] };
    for (unsigned i = 0; i < ARRAY_SIZE(images); i++) {
        images[i]->job = NULL;
        images[i]->pages = NULL;
        images[i]->dirty = NULL;
        images[i]->surf.address = 0;
        images[i]->surf.auxiliary = 0;
    }
    key.state.textures[0].image = key.state.textures[1].image = NULL;
    /* Linux x86-64 SSE rounding, flush-to-zero, exception masks and DAZ. */
    key.fp_control = __builtin_ia32_stmxcsr() & 0xffc0;
    return key;
}

/* Compare all the bytes read from the guest. The staging footprint can be
 * sparse for a destination, so prefix each visited page with its index. */
static bool lab_memo_bytes(const BxtRaster *r, const GArray *list,
                           LabMemoEntry *entry, bool write)
{
    const BxtImage *images[] = { &r->dst, &r->src[0], &r->src[1] };
    size_t size = list->len * sizeof(BxtTriangle);
    if (write) {
        for (unsigned i = 0; i < ARRAY_SIZE(images); i++) {
            const BxtImage *img = images[i];
            for (unsigned p = 0; p < img->count; p++) {
                if (img->pages[p]) {
                    size += 8 + MIN(4096u, img->surf.size - p * 4096u);
                }
            }
        }
        if (size > 24 * MiB) {
            return false;
        }
        entry->input = g_try_malloc(size);
        if (!entry->input) {
            return false;
        }
        entry->size = size;
        size = list->len * sizeof(BxtTriangle);
        memcpy(entry->input, list->data, size);
    } else if (size > entry->size || memcmp(entry->input, list->data, size)) {
        return false;
    }
    for (unsigned i = 0; i < ARRAY_SIZE(images); i++) {
        const BxtImage *img = images[i];
        for (unsigned p = 0; p < img->count; p++) {
            if (!img->pages[p]) {
                continue;
            }
            unsigned bytes = MIN(4096u, img->surf.size - p * 4096u);
            uint64_t id = ((uint64_t)i << 32) | p;
            if (size + 8 + bytes > entry->size) {
                return false;
            }
            uint8_t *data = entry->input + size;
            if (write) {
                memcpy(data, &id, 8);
                memcpy(data + 8, img->pages[p], bytes);
            } else if (memcmp(data, &id, 8) || memcmp(data + 8, img->pages[p], bytes)) {
                return false;
            }
            size += 8 + bytes;
        }
    }
    return size == entry->size;
}

static LabMemoEntry *lab_lookup(LabMemo *cache, const LabDraw *key,
                                const BxtRaster *r, const GArray *list)
{
    cache->tests++;
    for (unsigned i = 0; i < ARRAY_SIZE(cache->slots); i++) {
        LabMemoEntry *e = &cache->slots[i];
        if (e->input && e->key.state.ps == r->ps && e->key.area == key->area &&
            !memcmp(&e->key, key, sizeof(*key)) && lab_memo_bytes(r, list, e, false)) {
            e->last = cache->tests;
            cache->hits++;
            cache->fragments += e->fragments;
            return e;
        }
    }
    return NULL;
}

static void lab_remember(LabMemo *cache, const LabDraw *key,
                         const BxtRaster *r, const GArray *list)
{
    LabMemoEntry incoming = { .key = *key, .last = cache->tests,
                              .fragments = r->fragments };
    /* changed counts *every* pixel write that modifies a channel, including
     * overdraw. With zero changes the final pages are also the initial pages. */
    if (r->changed || !r->fragments || !lab_memo_bytes(r, list, &incoming, true)) {
        g_free(incoming.input);
        return;
    }
    LabMemoEntry *free_slot = NULL;
    while (!free_slot || cache->used + incoming.size > 256 * MiB) {
        LabMemoEntry *old = NULL;
        for (unsigned i = 0; i < ARRAY_SIZE(cache->slots); i++) {
            LabMemoEntry *e = &cache->slots[i];
            if (!e->input) {
                free_slot = e;
            } else if (!old || e->last < old->last) {
                old = e;
            }
        }
        if (free_slot && cache->used + incoming.size <= 256 * MiB) {
            break;
        }
        assert(old);
        cache->used -= old->size;
        g_clear_pointer(&old->input, g_free);
        free_slot = old;
    }
    *free_slot = incoming;
    cache->used += incoming.size;
    cache->stores++;
}
