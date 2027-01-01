/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Apollo Lake display, GGTT, logical rings and primary scanout for J285.
 * Only decoded operations retire. Unsupported jobs stay pending. */
#include "qemu/osdep.h"
#include "qapi/error.h"
#include "qemu/module.h"
#include "qemu/units.h"
#include "qemu/timer.h"
#include "qemu/coroutine.h"
#include "qemu/thread.h"
#include "hw/pci/pci_device.h"
#include "hw/pci/msi.h"
#include "../i386/e820_memory_layout.h"
#include "system/address-spaces.h"
#include "hw/core/irq.h"
#include "hw/core/qdev-properties.h"
#include "hw/intc/ioapic.h"
#include <math.h>
#include <zlib.h>

/* Timed observations only. Do not equate elapsed refresh periods, surface
 * latches, completed contexts or spatial variation with a new image. */
typedef struct {
    bool enabled;
    uint32_t ticks, missed, reads, lit, nonuniform, changes;
    uint32_t arms, latches, switches, aperture_writes, aperture_errors;
    uint32_t null_draws, contexts[4];
    uint32_t port_words, invalid, ignored, empty_rings, blits, stores;
    uint32_t resets, recovered;
    uint32_t vblank, vblank_ack, flip_irq, flip_ack;
    uint32_t vblank_merged, flip_merged;
    uint32_t *previous;
} ScanProbe;

typedef struct {
    uint32_t ctl, stride, pos, size, offset;
} PrimaryLayout;

enum { APL_A1_PAGES = 1920 * 720 * 4 / 4096, APL_PROOF_LIMIT = 12 };
typedef struct {
    uint64_t pages[APL_A1_PAGES], address, draws;
    uint32_t context, crc;
    bool valid;
} AplTarget;

typedef struct BxtPool BxtPool;

typedef struct {
    PCIDevice pci;
    MemoryRegion mmio, gtt, aperture, stolen;
    uint32_t *regs;
    uint32_t *primary, last_scan;
    bool captured, scanned[2], unmapped, live;
    bool gt_port, pipeline_trace, gen9_rect, gen9_eu, inspect_batch;
    unsigned rect_copies, rect_fills, traced_triangles;
    uint64_t raster_draws, raster_fragments, raster_writes;
    uint32_t raster_workers;
    BxtPool *raster_pool;
    uint64_t parallel_draws, parallel_pixels;
    unsigned recorded_changes, ccs_ops, observed_latches;
    bool verify_plane;
    unsigned target_count, target_next;
    AplTarget *targets;
    unsigned gt_accesses, gt_unknown, plane_changes;
    uint32_t last_plane[6];
    PrimaryLayout armed_layout, active_layout;
    unsigned completed, unsupported;
    unsigned empty_draws, direct_draws, indirect_draws;
    uint32_t plane_enables;
    ScanProbe probe;
    int status_fd;
    QEMUTimer *vblank;
    bool pending, flip[3];
    int64_t epoch[3];
    uint32_t frame[3];
    unsigned elsp_index[4];
    uint32_t elsp[4][4];
    bool blocked[4];
    /* One active render submission and the next ELSP pair. Timers, DMA and
     * the command processor all run under the device's normal BQL context. */
    uint32_t slice_us, resume_us, active_port[4], waiting_port[4];
    QEMUTimer *rcs_timer;
    Coroutine *rcs_work;
    bool rcs_active, rcs_waiting, rcs_cancel;
    int64_t slice_start;
    unsigned slices, queued_ports;
    GHashTable *state;
} AplGfx;

#define REG(a) s->regs[(a) / 4]

#define PAGE_MASK_48 0xfffffffff000ULL

/* Never let an invalid GTT entry address another device or recursively
 * dispatch into the GPU. Honor the PCI bus master and VT-d translation. */
static bool gpu_mem(AplGfx *s, uint64_t address, void *bytes, size_t size, bool write)
{
    MemTxAttrs attrs = { .memory = 1 };
    return pci_dma_rw(&s->pci, address, bytes, size,
                      write ? DMA_DIRECTION_FROM_DEVICE : DMA_DIRECTION_TO_DEVICE,
                      attrs) == MEMTX_OK;
}

static bool gtt_rw(AplGfx *s, uint64_t addr, void *data, size_t bytes, bool write)
{
    uint8_t *table = memory_region_get_ram_ptr(&s->gtt);
    if (addr > UINT32_MAX || bytes > (1ULL << 32) - addr) {
        return false;
    }
    while (bytes) {
        uint64_t pte = ldq_le_p(table + ((addr >> 12) << 3));
        size_t n = MIN(bytes, 4096 - (addr & 4095));
        if (!(pte & 1) ||
            !gpu_mem(s, (pte & PAGE_MASK_48) | (addr & 4095), data, n, write)) {
            return false;
        }
        data = (uint8_t *)data + n;
        addr += n;
        bytes -= n;
    }
    return true;
}

static uint64_t gm_read(void *opaque, hwaddr off, unsigned size)
{
    uint64_t v = 0;
    gtt_rw(opaque, off, &v, size, false);
    return le64_to_cpu(v);
}

static void gm_write(void *opaque, hwaddr off, uint64_t val, unsigned size)
{
    AplGfx *s = opaque;
    uint64_t v = cpu_to_le64(val);
    bool ok = gtt_rw(s, off, &v, size, true);
    if (s->probe.enabled) {
        s->probe.aperture_writes++;
        s->probe.aperture_errors += !ok;
    }
}

static const MemoryRegionOps gm_ops = {
    .read = gm_read, .write = gm_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 1, .max_access_size = 8, .unaligned = true },
    .impl = { .min_access_size = 1, .max_access_size = 8, .unaligned = true },
};

/* i915 GEN8_MASTER_IRQ groups, including the two engines sharing GT0. */
static const struct {
    uint32_t base, irq;
    unsigned shift;
} engines[] = {
    { 0x02000, 0x44300, 0 },
    { 0x12000, 0x44310, 0 },
    { 0x22000, 0x44300, 16 },
    { 0x1a000, 0x44330, 0 },
};

static uint32_t irq_state(AplGfx *s, uint32_t block)
{
    return REG(block + 8) & REG(block + 12) & ~REG(block + 4);
}

static void irq_update(AplGfx *s)
{
    uint32_t k = REG(0x44200) & 0x80000000u;
    uint32_t gt0 = irq_state(s, 0x44300);
    uint32_t gt1 = irq_state(s, 0x44310);
    k |= !!(gt0 & 0xffff);
    k |= !!(gt0 >> 16) << 1;
    k |= !!(gt1 & 0xffff) << 2;
    k |= !!(gt1 >> 16) << 3;
    k |= !!irq_state(s, 0x44330) << 6;
    for (unsigned i = 0; i < 3; i++) {
        k |= !!irq_state(s, 0x44400 + 16 * i) << (16 + i);
    }
    REG(0x44200) = k;
    bool high = (k & 0x80000000u) && (k & 0x7fffffffu);
    if (msi_enabled(&s->pci)) {
        if (high && !s->pending) {
            msi_notify(&s->pci, 0);
        }
    } else {
        pci_set_irq(&s->pci, high);
    }
    s->pending = high;
}

static void irq_raise(AplGfx *s, uint32_t block, uint32_t bits)
{
    uint32_t enabled = bits & REG(block + 12) & ~REG(block + 4);
    if (s->probe.enabled && block == 0x44400) {
        uint32_t merged = enabled & REG(block + 8);
        s->probe.vblank += !!(enabled & 1);
        s->probe.flip_irq += !!(enabled & 8);
        s->probe.vblank_merged += !!(merged & 1);
        s->probe.flip_merged += !!(merged & 8);
    }
    REG(block + 8) |= enabled;
    irq_update(s);
}

#define FRAME_NS 16666667

/* On Gen9 FRMCOUNT, plane latching and the vblank event coincide at
 * the start of horizontal sync on the last active line. */
static int64_t vblank_lead(AplGfx *s, unsigned crtc)
{
    unsigned ht = ((REG(0x60000 + crtc) >> 16) & 0x1fff) + 1;
    unsigned hs = (REG(0x60008 + crtc) & 0x1fff) + 1;
    unsigned vt = ((REG(0x6000c + crtc) >> 16) & 0x1fff) + 1;
    unsigned vb = (REG(0x60010 + crtc) & 0x1fff) + 1;
    if (vb > vt || hs > ht) {
        return 0;
    }
    return (int64_t)FRAME_NS * ((vt - vb + 1) * ht - hs) / (vt * ht);
}

static uint32_t scan_count(AplGfx *s, uint32_t pipe, bool line, int64_t now)
{
    unsigned crtc = pipe * 0x1000;
    uint32_t timing = REG(0x6000c + crtc);
    uint64_t elapsed = now - s->epoch[pipe];
    if (!(REG(0x70008 + crtc) & 0x80000000u)) {
        return 0;
    }
    unsigned height = ((timing >> 16) & 0x1fff) + 1;
    if (line) {
        unsigned ht = ((REG(0x60000 + crtc) >> 16) & 0x1fff) + 1;
        unsigned hs = (REG(0x60008 + crtc) & 0x1fff) + 1;
        /* PIPEDSL advances at hsync. HDMI and DVI lag DP by one line. */
        unsigned ddi = (REG(0x60400 + crtc) >> 24) & 7;
        unsigned lag = ddi < 2 ? 2 : 1;
        if (height <= lag || hs > ht) {
            return 0;
        }
        uint64_t pixel = (elapsed % FRAME_NS) * height * ht / FRAME_NS;
        return ((pixel + ht - hs) / ht + height - lag) % height;
    }
    return (elapsed + vblank_lead(s, crtc)) / FRAME_NS;
}

/* The viewer holds an empty, private file open while requesting a sample.
 * Unlink it before writing. A timeout cannot leave a previous frame to reuse. */
static void snapshot(AplGfx *s, unsigned pixels, unsigned different)
{
    struct stat status;
    int fd = open("frame.req", O_WRONLY | O_NONBLOCK | O_NOFOLLOW);
    if (fd < 0) {
        return;
    }
    if (fstat(fd, &status) == 0 && S_ISREG(status.st_mode) &&
        status.st_nlink == 1 && !status.st_size && unlink("frame.req") == 0) {
        uint32_t trailer[] = { cpu_to_le32(s->frame[0]), cpu_to_le32(different) };
        size_t bytes = pixels * sizeof(uint32_t);
        if (qemu_write_full(fd, s->primary, bytes) != bytes ||
            qemu_write_full(fd, trailer, sizeof(trailer)) != sizeof(trailer)) {
            fprintf(stderr, "APL display incomplete sample\n");
        }
    }
    close(fd);
}

enum Scanout { APL_PLANE_OFF, APL_MODE_UNSUPPORTED, APL_UNMAPPED, APL_UNIFORM, APL_PIXELS };

static void probe_checkpoint(AplGfx *s)
{
    const ScanProbe *p = &s->probe;
    fprintf(stderr, "APL scan ticks=%u missed=%u reads=%u lit=%u nonuniform=%u changes=%u "
            "arms=%u latches=%u switches=%u aperture=%u errors=%u null=%u "
            "rcs=%u vcs=%u bcs=%u vecs=%u "
            "words=%u invalid=%u ignored=%u pending=%u resets=%u recovered=%u "
            "emptyrings=%u blits=%u stores=%u vblank=%u vack=%u flipirq=%u fack=%u "
            "vmerged=%u fmerged=%u iir=%u\n",
            p->ticks, p->missed, p->reads, p->lit, p->nonuniform, p->changes,
            p->arms, p->latches, p->switches, p->aperture_writes, p->aperture_errors,
            p->null_draws, p->contexts[0], p->contexts[1], p->contexts[2], p->contexts[3],
            p->port_words, p->invalid, p->ignored, s->unsupported, p->resets, p->recovered,
            p->empty_rings, p->blits, p->stores,
            p->vblank, p->vblank_ack, p->flip_irq, p->flip_ack,
            p->vblank_merged, p->flip_merged, REG(0x44408) & 9);
}

/* Report the current primary plane separately from historical boot messages.
 * The repeated frame number lets the reader reject a partial update. */
static void display_state(AplGfx *s, enum Scanout state, uint32_t rgb, uint32_t different)
{
    if (s->status_fd < 0) {
        return;
    }
    unsigned blocked = 0;
    for (unsigned i = 0; i < G_N_ELEMENTS(s->blocked); i++) {
        blocked |= (unsigned)s->blocked[i] << i;
    }
    uint32_t sample[] = {
        cpu_to_le32(2), cpu_to_le32(s->frame[0]), cpu_to_le32(state),
        cpu_to_le32(rgb & 0xffffff), cpu_to_le32(different),
        cpu_to_le32(s->completed), cpu_to_le32(blocked),
        cpu_to_le32(s->empty_draws), cpu_to_le32(s->direct_draws),
        cpu_to_le32(s->indirect_draws), cpu_to_le32(s->plane_enables),
        cpu_to_le32(s->frame[0]),
    };
    if (pwrite(s->status_fd, sample, sizeof(sample), 0) != sizeof(sample)) {
        close(s->status_fd);
        s->status_fd = -1;
    }
}

/* An Intel X tile contains eight 512-byte rows in one GGTT page.
 * Read the active mapping one tile at a time, including nonadjacent pages. */
static bool read_x_tiles(AplGfx *s, uint64_t addr)
{
    uint32_t tile[8][128];

    for (unsigned y = 0; y < 720; y += 8) {
        for (unsigned x = 0; x < 1920; x += 128) {
            if (!gtt_rw(s, addr, tile, sizeof(tile), false)) {
                return false;
            }
            for (unsigned row = 0; row < 8; row++) {
                memcpy(s->primary + (y + row) * 1920 + x,
                       tile[row], sizeof(tile[row]));
            }
            addr += sizeof(tile);
        }
    }
    return true;
}

/* Cross-check every DMA page of the completed PPGTT target against the
 * latched GGTT range. The two addresses need not have the same value. */
static void verify_primary(AplGfx *s, uint32_t addr)
{
    uint8_t *ggtt = memory_region_get_ram_ptr(&s->gtt);
    if ((uint64_t)addr + APL_A1_PAGES*4096 > (1ULL << 32)) {
        return;
    }
    for (unsigned j = s->target_count; j-- > 0;) {
        AplTarget *t = &s->targets[j];
        if (!t->valid || t->pages[0] != (ldq_le_p(ggtt + ((addr >> 12)*8)) & PAGE_MASK_48)) {
            continue;
        }
        unsigned matches = 0;
        for (unsigned i = 0; i < APL_A1_PAGES; ++i) {
            uint64_t pte = ldq_le_p(ggtt + ((addr >> 12) + i)*8);
            matches += (pte & 1) && t->pages[i] == (pte & PAGE_MASK_48);
        }
        uint32_t crc = crc32(0, (const uint8_t *)s->primary, APL_A1_PAGES*4096);
        fprintf(stderr, "APL proof tick=%u frame=%u ctx=%x draws=%" PRIu64
                " ppgtt=%" PRIx64 " ggtt=%08x dma=%u/%u target=%08x scan=%08x"
                " pending=%x resets=%u\n", s->probe.ticks, s->frame[0], t->context,
                t->draws, t->address, addr, matches, APL_A1_PAGES, t->crc, crc,
                s->unsupported, s->probe.resets);
        t->valid = false;
        break;
    }
}

/* Measured 1920x720 XRGB8888 modes only, with no offset or rotation. */
static void read_primary(AplGfx *s)
{
    const PrimaryLayout *layout = &s->active_layout;
    uint32_t ctl = layout->ctl;
    bool x_tiled = (ctl & 0x1c00) == 0x0400;
    uint32_t addr = REG(0x701ac) & ~4095u;
    const unsigned pixels = 1920 * 720;
    uint32_t plane[] = { ctl, layout->stride, layout->pos, layout->size,
                         layout->offset, REG(0x701ac) };
    if (s->probe.enabled && s->plane_changes < 16 &&
        memcmp(s->last_plane, plane, sizeof(plane))) {
        memcpy(s->last_plane, plane, sizeof(plane));
        s->plane_changes++;
        fprintf(stderr, "APL A1 tick=%u ctl=%08x stride=%08x pos=%08x size=%08x "
                "offset=%08x live=%08x\n", s->probe.ticks,
                plane[0], plane[1], plane[2], plane[3], plane[4], plane[5]);
    }
    if (!(ctl & 0x80000000u)) {
        display_state(s, APL_PLANE_OFF, 0, 0);
        return;
    }
    /* Linear stride counts 64-byte units, tiled stride counts tiles. */
    if ((ctl & 0x8f109c03) != (x_tiled ? 0x84000400 : 0x84000000) ||
        layout->size != 0x02cf077f || layout->stride != (x_tiled ? 15 : 120) ||
        layout->offset || layout->pos || !addr) {
        display_state(s, APL_MODE_UNSUPPORTED, 0, 0);
        return;
    }
    if (!s->primary) {
        s->primary = g_new(uint32_t, pixels);
    }
    if (!(x_tiled ? read_x_tiles(s, addr) :
                      gtt_rw(s, addr, s->primary, pixels * 4, false))) {
        display_state(s, APL_UNMAPPED, 0, 0);
        if (!s->unmapped) {
            fprintf(stderr, "APL display unmapped\n");
            s->unmapped = true;
        }
        return;
    }
    if (s->verify_plane && x_tiled && s->target_count &&
        s->observed_latches != s->probe.latches) {
        verify_primary(s, addr);
    }
    uint32_t initial = le32_to_cpu(s->primary[0]);
    unsigned different = 0;
    for (unsigned i = 1; i < pixels; i++) {
        different += ((le32_to_cpu(s->primary[i]) ^ initial) & 0xffffff) != 0;
    }
    display_state(s, different ? APL_PIXELS : APL_UNIFORM, initial, different);
    if (s->probe.enabled) {
        ScanProbe *p = &s->probe;
        p->reads++;
        p->lit += different != 0 || (initial & 0xffffff) != 0;
        p->nonuniform += different != 0;
        if (p->previous) {
            for (unsigned i = 0; i < pixels; i++) {
                if ((s->primary[i] ^ p->previous[i]) & cpu_to_le32(0xffffff)) {
                    p->changes++;
                    break;
                }
            }
        }
    }
    if (!s->scanned[x_tiled]) {
        fprintf(stderr, "APL display 1920x720 %s XRGB8888\n",
                x_tiled ? "X-tiled" : "linear");
        s->scanned[x_tiled] = true;
    }
    if (s->live) {
        snapshot(s, pixels, different);
    }
    if (s->gen9_eu && s->probe.enabled && s->observed_latches != s->probe.latches) {
        struct timespec now;
        clock_gettime(CLOCK_MONOTONIC, &now);
        fprintf(stderr, "APL present us=%" PRIu64 " tick=%u frame=%u latch=%u live=%08x"
                " draws=%" PRIu64 " fragments=%" PRIu64 " changes=%u different=%u"
                " pending=%u resets=%u\n",
                (uint64_t)now.tv_sec * 1000000 + now.tv_nsec / 1000, s->probe.ticks,
                s->frame[0], s->probe.latches, addr, s->raster_draws, s->raster_fragments,
                s->probe.changes, different, s->unsupported, s->probe.resets);
        s->observed_latches = s->probe.latches;
    }
    if (s->pipeline_trace && s->gen9_eu && different && s->probe.enabled &&
        s->recorded_changes < 8 && s->probe.changes > s->recorded_changes) {
        char path[40];
        snprintf(path, sizeof(path), "scan-%02u.bgrx", s->probe.changes);
        FILE *file = fopen(path, "wbx");
        if (file) {
            size_t count = fwrite(s->primary, 4, pixels, file);
            if (fclose(file) || count != pixels) {
                unlink(path);
            } else {
                struct timespec now;
                clock_gettime(CLOCK_MONOTONIC, &now);
                fprintf(stderr, "APL scan %s tick=%u frame=%u us=%" PRIu64
                        " live=%08x draws=%" PRIu64 " different=%u\n",
                        path, s->probe.ticks, s->frame[0],
                        (uint64_t)now.tv_sec * 1000000 + now.tv_nsec / 1000,
                        addr, s->raster_draws, different);
            }
        }
        s->recorded_changes = s->probe.changes;
    }
    if (different && !s->captured) {
        fprintf(stderr, "APL display nonuniform (%u)\n", different);
        FILE *out = fopen("primary.bgrx", "wbx");
        if (out) {
            size_t count = fwrite(s->primary, sizeof(uint32_t), pixels, out);
            if (fclose(out) || count != pixels) {
                unlink("primary.bgrx");
            } else {
                s->captured = true;
            }
        }
    }
    if (s->probe.enabled) {
        uint32_t *previous = s->probe.previous;
        s->probe.previous = s->primary;
        s->primary = previous;
    }
}

static void scan_at(AplGfx *s, int64_t now)
{
    int64_t next = INT64_MAX;
    for (unsigned p = 0; p < 3; p++) {
        uint32_t crtc = p * 0x1000;
        if (!(REG(0x70008 + crtc) & 0x80000000u)) {
            continue;
        }
        uint32_t count = scan_count(s, p, false, now);
        if (count != s->frame[p]) {
            if (!p && s->probe.enabled) {
                ScanProbe *probe = &s->probe;
                probe->ticks++;
                probe->missed += count - s->frame[p] - 1;
                if (s->flip[p]) {
                    probe->switches += probe->latches &&
                        ((REG(0x701ac) ^ REG(0x7019c)) & ~4095u);
                    probe->latches++;
                }
            }
            s->frame[p] = count;
            uint32_t bits = 1;
            if (s->flip[p]) {
                if (!p) {
                    s->active_layout = s->armed_layout;
                }
                REG(0x701ac + crtc) = REG(0x7019c + crtc);
                bits |= 1u << 3;
                s->flip[p] = false;
                s->last_scan = 0;
            }
            irq_raise(s, 0x44400 + p * 16, bits);
            if (!p && (s->probe.enabled || !s->last_scan || count - s->last_scan >= 30)) {
                s->last_scan = count;
                read_primary(s);
                if (s->probe.enabled) {
                    probe_checkpoint(s);
                }
            }
        }
        next = MIN(next, s->epoch[p] + ((int64_t)count + 1) * FRAME_NS -
                         vblank_lead(s, crtc));
    }
    if (next != INT64_MAX) {
        timer_mod(s->vblank, next);
    }
}

static void scan_tick(void *opaque)
{
    scan_at(opaque, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL));
}

/* Gen9 logical ring buffers. A batch that needs an unsupported renderer is
 * left pending. Only signal the HWS and context interrupt after execution. */
typedef struct {
    AplGfx *s;
    GHashTable *state;
    uint64_t pdp[4], render_target;
    uint32_t base, desc;
    unsigned engine, budget, topology;
    bool user_irq;
} GpuJob;

static bool ppgtt_page(GpuJob *job, uint64_t addr, bool write, uint64_t *page)
{
    uint64_t table;
    int shift;
    if (((job->desc >> 3) & 3) == 3 && addr < 1ULL << 48) {
        table = job->pdp[0];
        shift = 39;
    } else if (addr <= UINT32_MAX && ((job->desc >> 3) & 3) == 1) {
        table = job->pdp[addr >> 30];
        shift = 21;
    } else {
        return false;
    }
    while (shift >= 12) {
        uint64_t entry;
        uint64_t off = ((addr >> shift) & 511) << 3;
        if (!(table & PAGE_MASK_48) ||
            !gpu_mem(job->s, (table & PAGE_MASK_48) + off, &entry, 8, false)) {
            return false;
        }
        table = le64_to_cpu(entry);
        if (!(table & 1) || (shift > 12 && (table & 128)) ||
            (write && !(table & 2))) {
            return false;
        }
        shift -= 9;
    }
    *page = table & PAGE_MASK_48;
    return true;
}

static void record_target(GpuJob *job)
{
    AplGfx *s = job->s;
    if (!s->verify_plane || !job->render_target) {
        return;
    }
    if (!s->targets) {
        s->targets = g_new0(AplTarget, APL_PROOF_LIMIT);
    }
    AplTarget *t = &s->targets[s->target_next];
    t->valid = false;
    s->target_next = (s->target_next + 1) % APL_PROOF_LIMIT;
    s->target_count = MIN(s->target_count + 1, APL_PROOF_LIMIT);
    t->draws = s->raster_draws;
    t->context = job->desc;
    t->address = job->render_target;
    g_autofree uint8_t *linear = g_malloc(APL_A1_PAGES * 4096);
    for (unsigned i = 0; i < APL_A1_PAGES; ++i) {
        uint8_t tile[4096];
        if (!ppgtt_page(job, t->address + i*4096, false, &t->pages[i]) ||
            !gpu_mem(s, t->pages[i], tile, sizeof(tile), false)) {
            return;
        }
        for (unsigned row = 0; row < 8; ++row) {
            unsigned off = ((i / 15) * 8 + row) * 7680 + (i % 15) * 512;
            memcpy(linear + off, tile + row*512, 512);
        }
    }
    for (unsigned k = 0; k < s->target_count; ++k) {
        if (s->targets[k].pages[0] == t->pages[0]) {
            s->targets[k].valid = false;
        }
    }
    t->crc = crc32(0, linear, APL_A1_PAGES * 4096);
    t->valid = true;
}

static bool ppgtt_rw(GpuJob *job, uint64_t addr, void *data, size_t n,
                     bool write)
{
    while (n) {
        uint64_t table;
        if (!ppgtt_page(job, addr, write, &table)) {
            return false;
        }
        size_t chunk = MIN(n, 4096 - (addr & 4095));
        if (!gpu_mem(job->s, (table & PAGE_MASK_48) + (addr & 4095),
                     data, chunk, write)) {
            return false;
        }
        data = (uint8_t *)data + chunk;
        addr += chunk;
        n -= chunk;
    }
    return true;
}

static bool job_rw(GpuJob *job, bool global, uint64_t addr, void *data, size_t n,
                   bool write)
{
    bool ok = global ? gtt_rw(job->s, addr, data, n, write) :
                       ppgtt_rw(job, addr, data, n, write);
    /* A fence write is not evidence that the rendering surface changed. */
    if (write && ok && job->s->probe.enabled) {
        job->s->probe.stores++;
    }
    return ok;
}

static uint64_t pair64(const uint32_t *p)
{
    return (uint64_t)p[1] << 32 | p[0];
}

static uint64_t gt_timestamp(void)
{
    /* Share the existing virtual 12.5 MHz time base with PIPE_CONTROL.
     * The selected XTAL divisor still needs a physical reference. */
    return qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) / 80;
}

static uint32_t gt_read(AplGfx *s, uint32_t offset)
{
    if (offset == 0x2358 || offset == 0x235c) {
        return gt_timestamp() >> (offset == 0x2358 ? 0 : 32);
    }
    return REG(offset);
}

static bool post_sync(GpuJob *job, uint32_t flags, bool global,
                      uint64_t address, uint64_t data, unsigned size)
{
    unsigned kind = (flags >> 14) & 3;
    if (!kind) {
        return true;
    }
    if (kind == 2) {
        return false;
    }
    if (kind == 3) {
        data = gt_timestamp();
    }
    data = cpu_to_le64(data);
    return job_rw(job, global, address, &data, size, true);
}

static bool register_list(AplGfx *s, uint32_t *words, unsigned length)
{
    if (!(length & 1)) {
        return false;
    }
    for (unsigned j = 1; j < length; j += 2) {
        unsigned offset = words[j] & 0x7ffffc;
        uint32_t value = words[j + 1];
        if ((offset >= 0xc800 && offset < 0xcd00) ||
            (offset >= 0x2710 && offset <= 0x27fc) ||
            offset == 0xe458 || offset == 0xe45c || offset == 0xe558 ||
            offset == 0xe55c || offset == 0xe658 || offset == 0xe65c || offset == 0xe758 ||
            (offset >= 0xb020 && offset <= 0xb098) ||
            (offset >= 0x24d0 && offset <= 0x24d8) ||
            offset == 0x4ab0 || offset == 0x2360 || offset == 0x2364 ||
            offset == 0x9840 || offset == 0x9888) {
            REG(offset) = value;
        } else if ((offset >= 0xe180 && offset < 0xe500) ||
                   (offset >= 0x7000 && offset < 0x7400) ||
                   offset == 0x2088 || offset == 0x2090 || offset == 0x2b04 ||
                   offset == 0x20c0 || offset == 0x2580 || (offset >= 0x20e0 && offset <= 0x20ec)) {
            uint32_t mask = value >> 16;
            REG(offset) = (REG(offset) & ~mask) | (value & mask);
        } else {
            if (s->probe.enabled && s->unsupported < 8) {
                fprintf(stderr, "APL LRI pending reg=%08x value=%08x\n", words[j], value);
            }
            return false;
        }
    }
    return true;
}

static unsigned get_length(uint32_t header)
{
    unsigned type = header >> 29;
    unsigned op = header >> 16;
    if (!type && (header >> 23) < 0x10) {
        return 1;
    }
    if (op == 0x6904 || op == 0x680b) {
        return 1;
    }
    if ((header >> 23) == 0x26) { /* MI_FLUSH_DW */
        return (header & 0x3f) + 2;
    }
    if (op == 0x7917 || (op >= 0x7843 && op <= 0x7847)) {
        return (header & 0x1ff) + 2;
    }
    return (header & 255) + 2;
}

static bool batch(GpuJob *job, uint64_t addr, bool global, int depth);

static const uint32_t *pipeline_state(GpuJob *job, unsigned op, size_t min_words)
{
    GBytes *bytes = g_hash_table_lookup(job->state, GUINT_TO_POINTER(op));
    return bytes && g_bytes_get_size(bytes) >= min_words * 4 ?
           g_bytes_get_data(bytes, NULL) : NULL;
}

static void trace_words(const char *label, uint64_t address, const uint32_t *words, size_t count)
{
    g_autoptr(GString) line = g_string_new("APL pipeline ");
    g_string_append_printf(line, "%s %" PRIx64, label, address);
    for (size_t i = 0; i < count; ++i) {
        g_string_append_printf(line, " %08x", words[i]);
    }
    fprintf(stderr, "%s\n", line->str);
}

static void trace_block(GpuJob *job, const char *label, uint64_t address, unsigned bytes)
{
    uint32_t data[512];
    bytes = MIN(bytes, sizeof(data));
    if (bytes && job_rw(job, false, address, data, bytes, false)) {
        for (size_t i = 0; i < bytes / 4; ++i) {
            data[i] = le32_to_cpu(data[i]);
        }
        trace_words(label, address, data, bytes / 4);
    }
}

/* Bound the read-only snapshot to the first draws. A state packet retained
 * across context changes may be stale. Record the descriptor with the draw. */
static void trace_pipeline(GpuJob *job, uint32_t *w, bool speculative)
{
    GHashTableIter it;
    gpointer key, value;
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    fprintf(stderr, "APL %s draw %" PRIu64 " ctx=%x topo=%u\n",
            speculative ? "queued" : "pipeline", (uint64_t)now.tv_sec * 1000000 +
            now.tv_nsec / 1000, job->desc, job->topology);
    trace_words("primitive", 0x7b00, w, 7);
    g_hash_table_iter_init(&it, job->state);
    while (g_hash_table_iter_next(&it, &key, &value)) {
        gsize size;
        const uint32_t *state = g_bytes_get_data(value, &size);
        if (GPOINTER_TO_UINT(key) > 0xffff) {
            continue;
        }
        trace_words("state", GPOINTER_TO_UINT(key), state, MIN(size / 4, 65));
        if (GPOINTER_TO_UINT(key) == 0x7808) {
            for (size_t i = 1; i + 4 <= size / 4 && i < 65; i += 4) {
                trace_block(job, "vb", pair64(state + i + 1), MIN(192u, state[i + 3]));
            }
        }
        if (GPOINTER_TO_UINT(key) == 0x780a && size == 20) {
            trace_block(job, "ib", pair64(state + 2), MIN(128u, state[4]));
        }
    }
    const uint32_t *base = pipeline_state(job, 0x6101, 12);
    if (!base) {
        return;
    }
    uint64_t surface = pair64(base + 4) & PAGE_MASK_48;
    uint64_t dynamic = pair64(base + 6) & PAGE_MASK_48;
    uint64_t instruction = pair64(base + 10) & PAGE_MASK_48;
    const uint32_t *pool = pipeline_state(job, 0x7919, 4);
    trace_block(job, "surface.base", surface, 256);
    if (pool && (pool[1] & 0x800)) {
        trace_block(job, "pool.base", pair64(pool + 1) & PAGE_MASK_48, 192);
    }
    trace_block(job, "dynamic.base", dynamic, 192);
    for (unsigned i = 0; i < 2; i++) {
        const uint32_t *edit = pipeline_state(job, i ? 0x7847 : 0x7843, 3);
        if (!edit || !pipeline_state(job, i ? 0x7847 : 0x7843, get_length(edit[0]))) {
            continue;
        }
        for (unsigned j = 2; j < MIN(18u, get_length(edit[0])); ++j) {
            trace_block(job, i ? "ps.edit" : "vs.edit", surface + ((edit[j] & 65535) << 6), 64);
        }
    }
    for (unsigned i = 0; i < 2; ++i) {
        const uint32_t *shader = pipeline_state(job, i ? 0x7820 : 0x7810, 4);
        const uint32_t *table = pipeline_state(job, i ? 0x782a : 0x7826, 2);
        if (!shader || !table) {
            continue;
        }
        trace_block(job, i ? "ps" : "vs", instruction + (pair64(shader + 1) & ~63ULL),
                    job->topology == 15 ? 256 : 2048);
        const uint32_t *constants = pipeline_state(job, i ? 0x7817 : 0x7815, 11);
        if (constants) {
            for (unsigned j = 0; j < 4; ++j) {
                unsigned length = (constants[1 + j / 2] >> ((j % 2)*16)) & 65535;
                if (length) {
                    trace_block(job, i ? "ps.constants" : "vs.constants",
                                pair64(constants + 3 + j*2) & ~31ULL, 32 * length);
                    trace_block(job, i ? "ps.relative" : "vs.relative",
                                dynamic + (pair64(constants + 3 + j*2) & ~31ULL), 32 * length);
                }
            }
        }
        unsigned count = MIN((shader[3] >> 18) & 255, 16u);
        uint32_t entries[16];
        uint64_t addr = surface + (table[1] & 0xffe0);
        if (count && job_rw(job, false, addr, entries, count * 4, false)) {
            for (unsigned j = 0; j < count; ++j) {
                uint64_t offset = le32_to_cpu(entries[j]) & ~63u;
                trace_block(job, i ? "ps.surface" : "vs.surface", surface + offset, 64);
            }
        }
    }
    const uint32_t *blend = pipeline_state(job, 0x7824, 2);
    if (blend) {
        trace_block(job, "blend", dynamic + (blend[1] & ~63u), 32);
    }
    const uint32_t *viewport = pipeline_state(job, 0x7821, 2);
    if (viewport) {
        trace_block(job, "viewport", dynamic + (viewport[1] & ~63u), 64);
    }
    const uint32_t *sampler = pipeline_state(job, 0x782f, 2);
    if (sampler) {
        trace_block(job, "sampler", dynamic + (sampler[1] & ~31u), 64);
    }
    const uint32_t *scissor = pipeline_state(job, 0x780f, 2);
    if (scissor && scissor[1]) {
        trace_block(job, "scissor", dynamic + (scissor[1] & ~31u), 8);
    }
}

#include "mmi_gen9.inc"
#include "mmi_gen9_raster.inc"

static bool render_checkpoint(GpuJob *job)
{
    AplGfx *s = job->s;
    if (job->engine || !s->rcs_work ||
        qemu_clock_get_us(QEMU_CLOCK_VIRTUAL) - s->slice_start < s->slice_us) {
        return true;
    }
    /* Yield only between complete draws. The context head, post-sync and
     * completion IRQ still depend on execution of the rest of the batch. */
    qemu_coroutine_yield();
    return !s->rcs_cancel;
}

static bool primitive(GpuJob *job, uint32_t *w, unsigned count)
{
    AplGfx *s = job->s;
    /* A direct list with fewer than the required vertices generates
     * no fragments. This includes the standard i915 null state batch. */
    if (count != 7) {
        return false;
    }
    if (w[0] & (1u << 10)) {
        s->indirect_draws++;
        return false;
    }
    /* A stream-output end offset is not a literal vertex count. */
    if (w[1] & (1u << 9)) {
        s->direct_draws++;
        return false;
    }
    unsigned topo = job->topology;
    unsigned vertices = w[2];
    /* Match the Gen9 i915 null-state primitive and VF topology within
     * the same submission. This cannot identify the submitting process. */
    if (s->probe.enabled && topo == 4 && count == 7 && w[0] == 0x7b000005 &&
        w[1] == 4 && vertices == 1 && !w[3] && w[4] == 1 && !w[5] && !w[6]) {
        s->probe.null_draws++;
    }
    if (!vertices || !w[4] || ((topo == 4 || topo == 5 || topo == 6) && vertices < 3)) {
        s->empty_draws++;
        return true;
    }
    s->direct_draws++;
    if (s->pipeline_trace && (topo == 15 ? s->direct_draws <= 2 :
                              s->traced_triangles++ < 10)) {
        trace_pipeline(job, w, false);
    }
    if (s->gen9_rect && topo == 15) {
        bool ok = gen9_rectangle(job, w);
        if (!ok && s->pipeline_trace && s->direct_draws > 2 && s->unsupported < 4) {
            trace_pipeline(job, w, false);
        }
        return ok && render_checkpoint(job);
    }
    if (s->gen9_eu && (topo == 4 || topo == 5 || topo == 6)) {
        bool ok = gen9_triangles(job, w);
        if (!ok && s->pipeline_trace && s->traced_triangles > 10 && s->unsupported < 4) {
            trace_pipeline(job, w, false);
        }
        return ok && render_checkpoint(job);
    }
    return false;
}

static bool command(GpuJob *job, uint32_t *w, unsigned n, unsigned depth)
{
    AplGfx *s = job->s;
    unsigned type = w[0] >> 29;
    if (type == 2 && s->probe.enabled) {
        s->probe.blits++;
    }
    if (type == 3) {
        unsigned op = w[0] >> 16;
        if (op == 0x7a00) {
            if (n != 6) {
                return false;
            }
            uint64_t address = pair64(w + 2) & ~7ULL;
            bool indexed = w[1] & (1u << 21);
            if (indexed) {
                address = (REG(job->base + 0x80) & ~4095u) + (address & 4095);
            }
            return post_sync(job, w[1], indexed || (w[1] & (1u << 24)),
                             address, pair64(w + 4), 8);
        }
        if (op == 0x7b00) {
            return primitive(job, w, n);
        }
        if (op == 0x784b) { /* 3DSTATE_VF_TOPOLOGY */
            if (n != 2) {
                return false;
            }
            job->topology = w[1] & 63;
            g_hash_table_replace(job->state, GUINT_TO_POINTER(op),
                                 g_bytes_new(w, n * 4));
            return true;
        }
        if (op == 0x6101 || op == 0x6102 || op == 0x680b ||
            op == 0x6904 || op == 0x7005 ||
            (op >= 0x7800 && op <= 0x7855) ||
            (op >= 0x7900 && op <= 0x791f)) {
            /* STATE_BASE_ADDRESS can modify just the dynamic heap. Preserve
             * bases and buffer limits whose modify-enable bit was clear. */
            if (op == 0x6101 && n == 19) {
                static const uint8_t fields[] = {1, 4, 6, 8, 10, 12, 13, 14, 15, 16};
                const uint32_t *before = pipeline_state(job, op, n);
                if (before) {
                    for (size_t i = 0; i < G_N_ELEMENTS(fields); i++) {
                        unsigned at = fields[i];
                        if (!(w[at] & 1)) {
                            w[at] = before[at];
                            if (at < 12 || at == 16) {
                                w[at + 1] = before[at + 1];
                            }
                        }
                    }
                }
            }
            if (op == 0x7847 && n >= 3 && (w[1] & 3) == 3) {
                /* EDIT updates the PS shadow table. A new binding table
                 * pointer publishes that state, including unchanged entries. */
                unsigned key = GEN9_PS_TABLE;
                const uint32_t *old = pipeline_state(job, key, 256);
                uint32_t next[256] = {0};
                if (old) {
                    for (unsigned block = 0; block < 16; ++block) {
                        if (!(w[1] & (1u << (16 + block)))) {
                            memcpy(next + block*16, old + block*16, 16 * sizeof(*next));
                        }
                    }
                }
                for (unsigned j = 2; j < n; ++j) {
                    next[(w[j] >> 16) & 255] = 0x10000 | (w[j] & 65535);
                }
                g_hash_table_replace(job->state, GUINT_TO_POINTER(key),
                                     g_bytes_new(next, sizeof(next)));
            }
            GBytes *state = g_bytes_new(w, n * 4);
            g_hash_table_replace(job->state, GUINT_TO_POINTER(op), state);
            return true;
        }
        return false;
    }
    if (type) {
        return false;
    }
    switch ((w[0] >> 23) & 63) {
    case 0x00: /* NOOP */
    case 0x04: /* flush: writes are already synchronous */
    case 0x05: /* arbitration check */
    case 0x08: /* arbitration toggle */
        return true;
    case 0x0d: /* MI_TOPOLOGY_FILTER: only the unfiltered mode */
        return w[0] == 0x06800000;
    case 0x07: { /* MI_REPORT_HEAD, HWSP DWORD 4 */
        uint32_t head = cpu_to_le32(REG(job->base + 0x34) + 4);
        return gtt_rw(s, (REG(job->base + 0x80) & ~4095u) + 16,
                      &head, 4, true);
    }
    case 0x02:
        job->user_irq = true;
        return true;
    case 0x20: {
        if (n != ((w[0] & (1u << 21)) ? 5 : 4)) {
            return false;
        }
        uint64_t val = cpu_to_le64(n == 5 ? pair64(w + 3) : w[3]);
        return job_rw(job, w[0] & (1u << 22), pair64(w + 1) & ~3ULL,
                      &val, (n - 3) * 4, true);
    }
    case 0x22:
        return register_list(s, w, n);
    case 0x24: { /* MI_STORE_REGISTER_MEM */
        if (n != 4 || (w[1] & ~0x7ffffc) || (w[2] & 3)) {
            return false;
        }
        uint32_t value = cpu_to_le32(gt_read(s, w[1]));
        return job_rw(job, w[0] & (1u << 22), pair64(w + 2), &value, sizeof(value), true);
    }
    case 0x28: { /* MI_REPORT_PERF_COUNT, Gen9 A32u40_A4u32_B8_C8 */
        if (n != 4 || job->engine || (w[1] & 0x3e) || ((REG(0x2b00) >> 2) & 7) != 5) {
            return false;
        }
        /* There are no EU hardware events in the register model. Preserve
         * the request ID, virtual clock and the active logical context. */
        uint32_t report[64] = { cpu_to_le32(w[3]), cpu_to_le32(gt_timestamp()),
                                cpu_to_le32(REG(0x2238)) };
        return job_rw(job, w[1] & 1, pair64(w + 1) & ~63ULL, report, sizeof(report), true);
    }
    case 0x26: {
        if (n != 5 && n != 4) {
            return false;
        }
        bool indexed = w[0] & (1u << 21);
        uint64_t address = pair64(w + 1) & ~7ULL;
        if (indexed) {
            address = (REG(job->base + 0x80) & ~4095u) + (address & 4095);
        }
        return post_sync(job, w[0], indexed || (w[1] & 4), address,
                         n == 5 ? pair64(w + 3) : w[3], (n - 3) * 4);
    }
    case 0x31:
        return n == 3 && batch(job, pair64(w + 1) & ~3ULL, !(w[0] & 256), depth + 1);
    default:
        return false;
    }
}

static void report_pending(GpuJob *job, uint64_t addr, bool global)
{
    uint8_t bytes[128];
    if (job_rw(job, global, addr, bytes, sizeof(bytes), false)) {
        g_autoptr(GString) line = g_string_new("APL pending words");
        for (size_t i = 0; i < sizeof(bytes); i += 4) {
            g_string_append_printf(line, " %08x", ldl_le_p(bytes + i));
        }
        fprintf(stderr, "%s\n", line->str);
    }
}

/* Inspect the rest of the same submitted batch using a private copy of
 * pipeline state. Never dispatch MI, synchronization, draw or BLT packets.
 * The "queued" records describe intent only and are excluded from the timeline. */
static void inspect_tail(GpuJob *job, uint64_t addr, bool global)
{
    GpuJob peek = *job;
    GHashTableIter it;
    gpointer key, value;
    peek.state = g_hash_table_new_full(g_direct_hash, g_direct_equal, NULL,
                                       (GDestroyNotify)g_bytes_unref);
    g_hash_table_iter_init(&it, job->state);
    while (g_hash_table_iter_next(&it, &key, &value)) {
        g_hash_table_insert(peek.state, key, g_bytes_ref(value));
    }
    unsigned draws = 0, left = MIN(job->budget, 65536u);
    while (left && draws < 128) {
        uint32_t w[513];
        if (!job_rw(&peek, global, addr, w, 4, false)) {
            break;
        }
        w[0] = le32_to_cpu(w[0]);
        unsigned op = w[0] >> 16, n = get_length(w[0]);
        if (w[0] >> 23 == 0x0a || w[0] >> 23 == 0x31 || n > left ||
            (n > 1 && !job_rw(&peek, global, addr+4, w+1, 4*(n-1), false))) {
            break;
        }
        for (unsigned j = 1; j < n; ++j) {
            w[j] = le32_to_cpu(w[j]);
        }
        if (op == 0x7b00 && n == 7) {
            trace_pipeline(&peek, w, true);
            ++draws;
        } else if (op == 0x6101 || op == 0x6102 || op == 0x680b ||
                   op == 0x6904 || (op >= 0x7800 && op <= 0x791f)) {
            if (!command(&peek, w, n, 0)) {
                break;
            }
        }
        left -= n;
        addr += n*4;
    }
    fprintf(stderr, "APL queued end count=%u\n", draws);
    g_hash_table_unref(peek.state);
}

static bool batch(GpuJob *job, uint64_t addr, bool global, int depth)
{
    if (depth > 2) {
        return false;
    }
    while (job->budget) {
        uint32_t w[513];
        if (!job_rw(job, global, addr, w, 4, false)) {
            return false;
        }
        w[0] = le32_to_cpu(w[0]);
        bool end = (w[0] >> 23) == 0xa;
        unsigned n = get_length(w[0]);
        if (n > job->budget ||
            (n > 1 && !job_rw(job, global, addr + 4, w + 1, 4 * (n - 1), false))) {
            return false;
        }
        job->budget -= n;
        if (end) {
            return true;
        }
        for (unsigned i = 1; i < n; i++) {
            w[i] = le32_to_cpu(w[i]);
        }
        if (!command(job, w, n, depth)) {
            if (!job->s->rcs_cancel && job->s->probe.enabled && job->s->unsupported < 8) {
                fprintf(stderr, "APL batch pending base=%x depth=%u addr=%" PRIx64
                        " op=%08x words=%u\n", job->base, depth, addr, w[0], n);
                report_pending(job, addr, global);
                if (job->s->inspect_batch && w[0] >> 16 == 0x7b00 && n == 7) {
                    inspect_tail(job, addr + 4*n, global);
                }
            }
            return false;
        }
        if (w[0] >> 23 == 0x31 && !(w[0] & (1u << 22))) {
            return true;
        }
        addr += n * 4;
    }
    return false;
}

static bool run_context(AplGfx *s, unsigned index, uint32_t desc)
{
    uint32_t base = engines[index].base;
    uint64_t page = (desc & ~4095u) + 4096ULL;
    uint8_t info[256];
    GpuJob job = { .s = s, .base = base, .engine = index, .desc = desc,
                   .budget = 1u << 18 };
    if (!(desc & 1) || !gtt_rw(s, page, info, sizeof(info), false)) {
        return false;
    }
    gpointer context = GUINT_TO_POINTER(desc & ~4095u);
    job.state = g_hash_table_lookup(s->state, context);
    if (!job.state) {
        if (g_hash_table_size(s->state) >= 128) {
            return false;
        }
        job.state = g_hash_table_new_full(g_direct_hash, g_direct_equal, NULL,
                                          (GDestroyNotify)g_bytes_unref);
        g_hash_table_insert(s->state, context, job.state);
    }
    const uint32_t *topology = pipeline_state(&job, 0x784b, 2);
    if (topology) {
        job.topology = topology[1] & 63;
    }
    uint32_t h = ldl_le_p(info + 0x14) & 0x1ffffc;
    uint32_t t = ldl_le_p(info + 0x1c) & 0x1ffff8;
    uint32_t addr = ldl_le_p(info + 0x24);
    uint32_t len = (ldl_le_p(info + 0x2c) & 0x1ff000) + 4096;
    if (ldl_le_p(info + 0x10) != (base + 0x34) || !addr ||
        len > 0x100000 || h >= len || t >= len) {
        return false;
    }
    for (unsigned i = 0; i < 4; i++) {
        job.pdp[i] = ((uint64_t)ldl_le_p(info + 0xc4 - i * 16) << 32) |
                     ldl_le_p(info + 0xcc - i * 16);
    }
    REG(base + 0x30) = t;
    REG(base + 0x34) = h;
    REG(base + 0x38) = addr;
    REG(base + 0x3c) = ldl_le_p(info + 0x2c);
    if (s->probe.enabled && h == t) {
        s->probe.empty_rings++;
    }
    while (h != t && job.budget) {
        uint32_t w[513];
        unsigned space = h < t ? t - h : len - h;
        if (!gtt_rw(s, (uint64_t)addr + h, w, 4, false)) {
            return false;
        }
        w[0] = le32_to_cpu(w[0]);
        unsigned n = get_length(w[0]);
        if (n > job.budget || n * 4 > space ||
            (n > 1 && !gtt_rw(s, (uint64_t)addr + h + 4, w + 1,
                              (n - 1) * 4, false))) {
            return false;
        }
        for (unsigned i = 1; i < n; i++) {
            w[i] = le32_to_cpu(w[i]);
        }
        job.budget -= n;
        if (!command(&job, w, n, 0)) {
            if (!s->rcs_cancel && s->probe.enabled && s->unsupported < 8) {
                fprintf(stderr, "APL ring pending base=%x head=%x op=%08x words=%u\n",
                        base, h, w[0], n);
                report_pending(&job, (uint64_t)addr + h, true);
            }
            return false;
        }
        h = (h + 4 * n) % len;
        REG(base + 0x34) = h;
    }
    if (h != t) {
        return false;
    }
    uint32_t end = cpu_to_le32(h);
    if (!gtt_rw(s, page + 0x14, &end, 4, true)) {
        return false;
    }
    record_target(&job);
    if (job.user_irq) {
        irq_raise(s, engines[index].irq, 1u << engines[index].shift);
    }
    if (s->probe.enabled) {
        s->probe.contexts[index]++;
    }
    if (++s->completed <= 12) {
        fprintf(stderr, "APL context complete %u\n", s->completed);
    }
    return true;
}

static void record_status(AplGfx *s, unsigned index, uint32_t code, uint32_t id)
{
    uint32_t base = engines[index].base;
    uint32_t *p = &REG(base + 0x3a0);
    uint32_t next = ((*p & 7) + 1) % 6;
    REG(base + 0x370 + next * 8) = code;
    REG(base + 0x374 + next * 8) = id;
    *p = (*p & ~7u) | next;
    irq_raise(s, engines[index].irq, 256u << engines[index].shift);
}

static void execute_port(AplGfx *s, unsigned i, const uint32_t *port)
{
    uint32_t base = engines[i].base;
    unsigned count = (port[1] & 1) ? 2 : 1;
    REG(base + 0x234) = 0x20008;
    REG(base + 0x238) = port[2];
    record_status(s, i, 1, 0);
    for (unsigned j = 0; j < count; j++) {
        uint32_t id = port[2 - 2 * j];
        if (!run_context(s, i, port[3 - 2 * j])) {
            if (s->rcs_cancel) {
                return;
            }
            if (s->unsupported++ < 8) {
                fprintf(stderr, "APL context pending on engine %u\n", i);
            }
            s->blocked[i] = true;
            return;
        }
        bool more = j + 1 < count;
        REG(base + 0x234) = more ? 0x40010 : 0;
        REG(base + 0x238) = more ? port[0] : 0;
        record_status(s, i, more ? 0x14 : 0x18, id);
    }
}

static void coroutine_fn rcs_execute(void *opaque)
{
    AplGfx *s = opaque;
    execute_port(s, 0, s->active_port);
    s->rcs_work = NULL;
}

static void rcs_resume(void *opaque)
{
    AplGfx *s = opaque;
    if (!s->rcs_work) {
        s->rcs_work = qemu_coroutine_create(rcs_execute, s);
    }
    s->slice_start = qemu_clock_get_us(QEMU_CLOCK_VIRTUAL);
    qemu_coroutine_enter(s->rcs_work);
    int64_t now = qemu_clock_get_us(QEMU_CLOCK_VIRTUAL);
    if (s->probe.enabled && (++s->slices <= 4 || !(s->slices % 256) ||
                             now - s->slice_start > 100000)) {
        fprintf(stderr, "APL RCS slice=%u end_us=%" PRId64 " duration_us=%" PRId64
                " more=%u queued=%u\n", s->slices, now, now - s->slice_start,
                !!s->rcs_work, s->queued_ports);
    }
    if (!s->rcs_work) {
        if (!s->rcs_waiting || s->blocked[0]) {
            s->rcs_active = false;
            return;
        }
        memcpy(s->active_port, s->waiting_port, sizeof(s->active_port));
        s->rcs_waiting = false;
        REG(0x2234) = 0x20008;
        REG(0x2238) = s->active_port[2];
    }
    timer_mod(s->rcs_timer, (now + s->resume_us) * 1000);
}

static void rcs_stop(AplGfx *s)
{
    if (s->rcs_timer) {
        timer_del(s->rcs_timer);
    }
    if (s->rcs_work) {
        s->rcs_cancel = true;
        qemu_coroutine_enter(s->rcs_work);
        assert(!s->rcs_work);
        s->rcs_cancel = false;
    }
    s->rcs_active = s->rcs_waiting = false;
}

static void submission(AplGfx *s, uint32_t base, uint32_t val)
{
    unsigned i = base == 0x1a000 ? 3 : (base - 0x2000) >> 16;
    unsigned p = s->elsp_index[i]++ & 3;
    uint32_t *port = s->elsp[i];
    port[p] = val;
    if (s->probe.enabled) {
        s->probe.port_words++;
        if (p == 3 && !(port[3] & 1)) {
            s->probe.invalid++;
        }
    }
    if (p != 3 || !(port[3] & 1)) {
        return;
    }
    if (s->blocked[i]) {
        if (s->probe.enabled) {
            s->probe.ignored++;
        }
        REG(base + 0x234) |= 4;
        return;
    }
    if (i || !s->slice_us) {
        execute_port(s, i, port);
    } else if (!s->rcs_active) {
        memcpy(s->active_port, port, sizeof(s->active_port));
        s->rcs_active = true;
        REG(base + 0x234) = 0x20008;
        REG(base + 0x238) = port[2];
        timer_mod(s->rcs_timer, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + 1);
    } else if (!s->rcs_waiting) {
        memcpy(s->waiting_port, port, sizeof(s->waiting_port));
        s->queued_ports++;
        s->rcs_waiting = true;
        REG(base + 0x234) |= 4;
    } else {
        /* Never retire a descriptor that did not fit. */
        rcs_stop(s);
        s->blocked[i] = true;
        ++s->unsupported;
        fprintf(stderr, "APL RCS submission queue full\n");
    }
}

static void update_wells(AplGfx *s)
{
    uint32_t req = 0;
    for (unsigned r = 0x45400; r <= 0x4540c; r += 4) {
        req |= REG(r) & 0xaaaaaaaa;
    }
    for (unsigned r = 0x45400; r <= 0x4540c; r += 4) {
        REG(r) = (REG(r) & 0xaaaaaaaa) | (req >> 1);
    }
    REG(0x42000) = 0x88000000 | ((req & (1u << 29)) >> 3) |
                   ((req & (1u << 31)) >> 6);
}

/* Gen9 forcewake domains, as in __gen9_fw_ranges of the Linux i915 driver
 * (drivers/gpu/drm/i915/intel_uncore.c, MIT). Support the register windows
 * used by GT counters only. No path to ELSP, reset or the port. */
static bool gt_target(uint32_t address, unsigned selector)
{
    if ((address & 3) || address < 0x2000 || address >= 0x40000 ||
        address == 0x941c || address == 0xa278 || address == 0xa188 ||
        address == 0xa270 || address == 0xa008 || address == 0xa00c ||
        address == 0xa23c || address == 0xa240 ||
        address == 0x31034 || address == 0x320f8) {
        return false;
    }
    for (unsigned i = 0; i < G_N_ELEMENTS(engines); i++) {
        unsigned off = address - engines[i].base;
        if (off == 0x30 || off == 0x230 || off == 0x3a0 || off == 0xd0) {
            return false;
        }
    }
    if (address >= 0x9400 && address < 0x9800) {
        return selector == 3;
    }
    if ((address >= 0x2000 && address < 0x4000) ||
        (address >= 0x5200 && address < 0x8000) ||
        (address >= 0x8140 && address < 0x8160) ||
        (address >= 0x8300 && address < 0x8500) ||
        (address >= 0x8c00 && address < 0x8d00) ||
        (address >= 0xb000 && address < 0xb480) ||
        (address >= 0xe000 && address < 0xe900) ||
        (address >= 0x24400 && address < 0x24800)) {
        return selector == 1;
    }
    if ((address >= 0x8130 && address < 0x8140) ||
        (address >= 0x8800 && address < 0x8a00) ||
        (address >= 0xd000 && address < 0xd800) ||
        (address >= 0x12000 && address < 0x14000) ||
        (address >= 0x1a000 && address < 0x1ea00) ||
        address >= 0x30000) {
        return selector == 2;
    }
    return selector == 0;
}

static uint32_t power_write(AplGfx *s, uint32_t reg, uint32_t prev, uint32_t v)
{
    switch (reg) {
    case 0x0f44: {
        /* SW0088 SetRC6MMIO uses this port before creating a metrics
         * object. Back both views by the same RC_CONTROL register. */
        if (!s->gt_port || !(v & (1u << 31))) {
            return v;
        }
        uint32_t target = v & 0x3ffff;
        uint32_t op = (v >> 24) & 15;
        if ((v & 0x40fc0000) || op > 1 || !gt_target(target, (v >> 28) & 3)) {
            if (++s->gt_unknown <= 8) {
                fprintf(stderr, "APL GT pending command=%08x data=%08x\n", v, REG(0xf40));
            }
            return v;
        }
        if (op) {
            REG(0xf40) = gt_read(s, target);
        } else {
            REG(target) = REG(0xf40);
        }
        if (++s->gt_accesses <= 16) {
            fprintf(stderr, "APL GT %s reg=%05x value=%08x\n",
                    op ? "read" : "write", target, REG(target));
        }
        return v & ~(1u << 31);
    }
    case 0x23a0:
    case 0x123a0:
    case 0x1a3a0:
    case 0x223a0:
        return (prev & ~((v >> 16) & 0x700)) | (v & (v >> 16) & 0x700);
    case 0x20d0:
    case 0x120d0:
    case 0x1a0d0:
    case 0x220d0:
        return v & 1 ? 3 : 0;
    case 0x2230:
    case 0x12230:
    case 0x1a230:
    case 0x22230:
        submission(s, reg - 0x230, v);
        return 0;
    case 0xa278:
    case 0xa188:
    case 0xa270: {
        uint32_t ack = reg == 0xa278 ? 0xd84 : reg == 0xa188 ? 0x130044 : 0xd88;
        uint32_t mask = v >> 16;
        REG(ack) = (prev & ~mask) | (v & mask);
        return REG(ack);
    }
    case 0x941c: /* GDRST: no resident microcontroller state after reset. */
        if (s->probe.enabled && (v & 0x1f)) {
            s->probe.resets++;
        }
        for (unsigned i = 0; i < G_N_ELEMENTS(engines); i++) {
            unsigned reset = i == 3 ? 4 : i + 1;
            if (v & (1u | (1u << reset))) {
                if (!i) {
                    rcs_stop(s);
                }
                if (s->probe.enabled && s->blocked[i]) {
                    s->probe.recovered++;
                }
                s->blocked[i] = false;
                REG(engines[i].base + 0x234) = 0;
                REG(engines[i].base + 0x238) = 0;
                REG(engines[i].base + 0x3a0) = 0;
                s->elsp_index[i] = 0;
            }
        }
        return 0;
    case 0x45400:
    case 0x45404:
    case 0x45408:
    case 0x4540c:
        REG(reg) = v;
        update_wells(s);
        return REG(reg);
    case 0x138124: /* PCODE mailbox */
        if (v & (1u << 31)) {
            if ((v & 0xff) == 6 && REG(0x138128) < 2) {
                /* Two groups of four watermark latencies, in microseconds.
                 * This synchronous RAM model has no DRAM power transitions.
                 * Use i915's 2 us floor at all eight levels. */
                REG(0x138128) = 0x02020202;
                return 0;
            }
            return (v & 0xff) == 0x17 ? 0 : 1;
        }
        break;
    case 0x138090:
        REG(0x162000) = (v & 2) ? 1u << 16 : 1u << 7;
        REG(0x16218c) = (v & 2) ? 1u << 22 : 0;
        REG(0x6c000) = (v & 1) ? 1u << 16 : 1u << 7;
        REG(0x6c18c) = (v & 1) ? 1u << 22 : 0;
        break;
    /* Broxton PCS_DW12 group writes reach both lane pairs. The group
     * register itself is write-only. i915 reads back LN01 and LN23. */
    case 0x162c30:
    case 0x6cc30:
        REG(reg - 0x800) = v;
        REG(reg - 0x600) = v;
        return 0;
    case 0x6ce30:
        REG(0x6c830) = v;
        REG(0x6ca30) = v;
        return 0;
    case 0x46070: /* Display engine PLL */
    case 0x46074: /* Port PLL A, B and C */
    case 0x46078:
    case 0x4607c:
    case 0x46080: /* DSI PLL */
    case 0x45008: /* DBUF */
    case 0x70008:
    case 0x71008:
    case 0x72008:
    case 0x7f008:
        return (v & ~(1u << 30)) | ((v & (1u << 31)) >> 1);
    }
    return v;
}

/* A late main-loop timer must not let the driver see a new frame
 * counter before latching the preceding flip and raising its interrupt. */
static void catch_up_pipe(AplGfx *s, unsigned p, int64_t now)
{
    if ((REG(0x70008 + p * 0x1000) & 0x80000000u) &&
        scan_count(s, p, false, now) != s->frame[p]) {
        scan_at(s, now);
    }
}

static uint64_t gfx_read(void *opaque, hwaddr off, unsigned size)
{
    AplGfx *s = opaque;
    /* A single MMIO read must use one instant for the line, frame and
     * active surface, even if the read straddles the vblank boundary. */
    unsigned reg = off & 0xffc;
    uint32_t val;
    if (off >= 0x70000 && off < 0x73000 &&
        (reg == 0 || reg == 0x40 || reg == 0x1ac)) {
        unsigned p = (off - 0x70000) / 4096;
        int64_t now = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);
        catch_up_pipe(s, p, now);
        val = reg == 0 ? scan_count(s, p, true, now) :
              reg == 0x40 ? s->frame[p] : REG(off);
    } else {
        val = gt_read(s, off & ~3u);
    }
    return val >> (8*(off%4));
}

static void gfx_write(void *opaque, hwaddr off, uint64_t value,
                      unsigned size)
{
    AplGfx *s = opaque;
    if (off >= 0x70000 && off < 0x73000 && (off & 4095) == 0x19c) {
        catch_up_pipe(s, (off - 0x70000) / 4096, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL));
    }
    int sh = 8*(off%4);
    uint32_t mask = (UINT32_MAX >> (32 - size*8)) << sh;
    uint32_t prev = s->regs[off/4];
    uint32_t val = (prev & ~mask) | ((value << sh) & mask);
    if (off == 0x44200 || (off >= 0x44300 && off < 0x44500)) {
        if ((off & 15) == 8) {
            if (s->probe.enabled && off == 0x44408) {
                /* Count write-one-to-clear on a pending bit, not writes
                 * to an already clear register during driver startup. */
                uint32_t cleared = prev & val & mask;
                s->probe.vblank_ack += !!(cleared & 1);
                s->probe.flip_ack += !!(cleared & 8);
            }
            val = prev & ~(val & mask);
        }
        REG(off) = val;
        irq_update(s);
        return;
    }
    s->regs[off/4] = power_write(s, off, prev, val);
    if (off >= 0x70000 && off < 0x73000) {
        unsigned p = (off - 0x70000) / 4096;
        /* Broxton CURCNTR and PLANE_CTL. Keep a cumulative record of
         * enable writes, including the top plane shared with the cursor.
         * Only the primary plane of pipe A has a pixel reader. */
        unsigned plane = (off >> 8) & 15;
        if ((off & 0xfc) == 0x80 && plane <= (p == 2 ? 3 : 4) &&
            (val & (plane ? 0x80000000u : 0x27u))) {
            s->plane_enables |= 1u << (5 * p + plane);
        }
        if ((off & 4095) == 8 && (val & ~prev & 0x80000000u)) {
            s->epoch[p] = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);
            s->frame[p] = 0;
            scan_at(s, s->epoch[p]);
        }
        if ((off & 4095) == 8 && (prev & ~val & 0x80000000u)) {
            s->frame[p] = 0;
            if (!p) {
                display_state(s, APL_PLANE_OFF, 0, 0);
                s->last_scan = 0;
            }
        }
        if ((off & 4095) == 0x19c) {
            if (!p) {
                /* PLANE_SURF arms the layout. Until the same flip latches,
                 * the old live surface still uses its own format and pitch. */
                s->armed_layout = (PrimaryLayout) {
                    .ctl = REG(0x70180), .stride = REG(0x70188),
                    .pos = REG(0x7018c), .size = REG(0x70190),
                    .offset = REG(0x701a4),
                };
                if (s->probe.enabled) {
                    s->probe.arms++;
                }
            }
            s->flip[p] = true;
        }
    }
}

static const MemoryRegionOps gfx_ops = {
    .read = gfx_read, .write = gfx_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 1, .max_access_size = 4 },
};

static void gfx_realize(PCIDevice *pci, Error **errp)
{
    AplGfx *s = (AplGfx *)pci;
    if (s->raster_workers && (!s->gen9_eu || s->raster_workers < 2 || s->raster_workers > 8)) {
        error_setg(errp, "Parallel rasterization needs Gen9 EU and 2..8 workers");
        return;
    }
    s->status_fd = -1;
    s->regs = g_new0(uint32_t, 4*MiB);
    /* Broxton GT: one slice, 3 x 6 or 2 x 6 execution units. */
    REG(0x9120) = (1u << 25) | (pci_get_word(pci->config + PCI_DEVICE_ID) == 0x5a84 ?
                             8u << 20 : 12u << 20);
    REG(0x9134) = pci_get_word(pci->config + PCI_DEVICE_ID) == 0x5a84 ?
                  0xffc0c0c0 : 0xffffc0c0;
    REG(0x45400) = 1u << 29;
    update_wells(s);
    s->state = g_hash_table_new_full(g_direct_hash, g_direct_equal, NULL,
                                     (GDestroyNotify)g_hash_table_unref);
    s->vblank = timer_new_ns(QEMU_CLOCK_VIRTUAL, scan_tick, s);
    if (s->slice_us) {
        s->rcs_timer = timer_new_ns(QEMU_CLOCK_VIRTUAL, rcs_resume, s);
    }
    for (unsigned r = 0x44304; r < 0x44500; r += 16) {
        REG(r) = 0xffffffffu;
    }
    pci->config[PCI_INTERRUPT_PIN]=1;
    if (msi_init(pci, 0x90, 1, true, false, errp)) {
        return;
    }
    pci_set_word(pci->config + 0x50, 0x2c0);
    pci_set_long(pci->config + 0x5c, 0x80800000);
    memory_region_init_ram(&s->stolen, OBJECT(s), "graphics-stolen", 72*MiB, &error_fatal);
    memory_region_add_subregion_overlap(get_system_memory(), 0x80000000,
                                        &s->stolen, 2);
    e820_add_entry(0x80000000, 72*MiB, E820_RESERVED);
    memory_region_init_io(&s->mmio, OBJECT(s), &gfx_ops, s, "graphics-bar0", 16*MiB);
    memory_region_init_ram(&s->gtt, OBJECT(s), "graphics-gtt", 8*MiB, &error_fatal);
    memory_region_add_subregion(&s->mmio, 8*MiB, &s->gtt);
    pci_register_bar(pci, 0, PCI_BASE_ADDRESS_MEM_TYPE_64, &s->mmio);
    memory_region_init_io(&s->aperture, OBJECT(s), &gm_ops, s, "graphics-aperture", 256 * MiB);
    pci_register_bar(pci, 2, PCI_BASE_ADDRESS_MEM_TYPE_64 | PCI_BASE_ADDRESS_MEM_PREFETCH,
                     &s->aperture);
    s->status_fd = open("scan.state", O_CREAT | O_EXCL | O_WRONLY | O_NOFOLLOW, 0600);
}

static void gfx_exit(PCIDevice *pci)
{
    AplGfx *s = (AplGfx *)pci;
    rcs_stop(s);
    gen9_pool_close(s);
    if (s->rcs_timer) {
        timer_free(s->rcs_timer);
    }
    timer_free(s->vblank);
    if (s->status_fd >= 0) {
        close(s->status_fd);
    }
    g_hash_table_unref(s->state);
    memory_region_del_subregion(get_system_memory(), &s->stolen);
    g_free(s->primary);
    g_free(s->probe.previous);
    g_free(s->targets);
    g_free(s->regs);
    msi_uninit(pci);
}

static const Property gfx_props[] = {
    DEFINE_PROP_BOOL("x-live-frame", AplGfx, live, false),
    DEFINE_PROP_BOOL("x-scan-each", AplGfx, probe.enabled, false),
    DEFINE_PROP_BOOL("x-gt-port", AplGfx, gt_port, false),
    DEFINE_PROP_BOOL("x-pipeline-trace", AplGfx, pipeline_trace, false),
    DEFINE_PROP_BOOL("x-verify-plane", AplGfx, verify_plane, false),
    DEFINE_PROP_BOOL("x-gen9-rect", AplGfx, gen9_rect, false),
    DEFINE_PROP_BOOL("x-gen9-eu", AplGfx, gen9_eu, false),
    DEFINE_PROP_UINT32("x-raster-workers", AplGfx, raster_workers, 0),
    DEFINE_PROP_UINT32("x-rcs-slice-us", AplGfx, slice_us, 0),
    DEFINE_PROP_UINT32("x-rcs-resume-us", AplGfx, resume_us, 100),
    DEFINE_PROP_BOOL("x-inspect-batch", AplGfx, inspect_batch, false),
};

static void gfx_init(ObjectClass *oc, const void *variant)
{
    device_class_set_props(DEVICE_CLASS(oc), gfx_props);
    PCIDeviceClass *pc = PCI_DEVICE_CLASS(oc);
    pc->realize = gfx_realize;
    pc->exit = gfx_exit;
    pc->class_id = PCI_CLASS_DISPLAY_VGA;
    pc->vendor_id = PCI_VENDOR_ID_INTEL;
    pc->device_id = (uintptr_t)variant;
    /* SW 0088 ESEL materials target the 12-EU 5a85 at revision 0b. */
    pc->revision = (uintptr_t)variant == 0x5a85 ? 0x0b : 0x0c;
}

/* Apollo Lake community pads. Optional bench inputs are connected only to North. */
typedef struct {
    MemoryRegion mmio;
    unsigned count;
    uint32_t cfg[78][2];
    qemu_irq irq, request;
    uint32_t enable, status;
    bool input;
    uint32_t lvds_lock_ms;
    unsigned lock_reads;
    bool lock_seen;
} AplPads;

static const struct {
    unsigned port, count;
    const char *name;
} communities[] = {
    { 0xc5, 78, "apl-north" }, { 0xc4, 77, "apl-northwest" },
    { 0xc7, 47, "apl-west" }, { 0xc0, 43, "apl-southwest" },
};

static uint64_t pads_read(void *opaque, hwaddr off, unsigned size)
{
    AplPads *p = opaque;
    if (p->irq && (off == 0x200 || off == 0x210)) {
        return off == 0x200 ? p->status : p->enable;
    }
    if (off == 0x0c) {
        return 0x500;
    }
    if (off < 0x500 || off >= 0x500 + p->count * 8) {
        return 0;
    }
    unsigned pin = (off - 0x500) >> 3;
    unsigned word = (off >> 2) & 1;
    uint32_t value = p->cfg[pin][word];
    if (!word) {
        bool input = !(value & (1u << 9));
        bool driver = !(value & (1u << 8));
        unsigned pull = (p->cfg[pin][1] >> 10) & 15;
        bool high = p->irq && pin == 4 ? p->input : pull > 8;
        if (pin == 10 && p->lvds_lock_ms) {
            int64_t now = qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL);
            high = now >= p->lvds_lock_ms;
            if (!p->lock_reads++ || p->lock_seen != high) {
                fprintf(stderr, "APL North10 virtual_ms=%" PRId64 " carrier=%d cfg=%08x reads=%u\n",
                        now, high, value, p->lock_reads);
                p->lock_seen = high;
            }
        }
        if (input && (driver ? (value & 1) : high)) {
            value |= 2;
        }
    }
    return value;
}

static void pads_write(void *opaque, hwaddr off, uint64_t value, unsigned size)
{
    AplPads *p = opaque;
    if (p->irq && off == 0x210) {
        p->enable = value;
    } else if (p->irq && off == 0x200) {
        p->status &= ~value;
    }
    if (off < 0x500 || off >= 0x500 + p->count * 8) {
        return;
    }
    unsigned pin = (off - 0x500) >> 3;
    unsigned word = (off >> 2) & 1;
    uint32_t old = p->cfg[pin][word];
    p->cfg[pin][word] = word ? (value & ~255u) | (old & 255) : value & ~2u;
    if (p->request && pin == 5 && !word) {
        qemu_set_irq(p->request, (value & 0x101) == 1);
    }
}

static const MemoryRegionOps pads_ops = {
    .read = pads_read,
    .write = pads_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4 },
};

typedef struct {
    PCIDevice pci;
    AplPads pads[G_N_ELEMENTS(communities)];
    MemoryRegion mch;
    DeviceState *spi;
    uint32_t lvds_lock_ms;
} AplBridge;

static void north_input(void *opaque, int pin, int level)
{
    AplPads *p = opaque;
    if (p->input == !!level) {
        return;
    }
    p->input = level;
    if ((p->cfg[4][0] & (1u << 20)) && (p->enable & 16)) {
        p->status |= 16;
        qemu_irq_pulse(p->irq);
    }
}

static void bridge_realize(PCIDevice *pci, Error **errp)
{
    AplBridge *s = (AplBridge *)pci;
    uint8_t *regs;
    if (s->lvds_lock_ms) {
        /* Model the receiver's LOCK wire only. This supplies no video,
         * CSI status, driver results or DisplayManager annotations. */
        s->pads[0].lvds_lock_ms = s->lvds_lock_ms;
        s->pads[0].cfg[10][0] = 0x100;
    }
    if (s->spi) {
        Object *io = object_resolve_path_type("", TYPE_IOAPIC, NULL);
        AplPads *p = &s->pads[0];
        if (!io || PCI_FUNC(PCI_DEVICE(s->spi)->devfn) != 1) {
            error_setg(errp, "SPI test requires one virtual IOAPIC and SPI function 1");
            return;
        }
        /* Virtual route inside Q35's 24 inputs. This is not the APL pin map. */
        p->cfg[4][0] = 0x100;
        p->cfg[4][1] = 18;
        p->irq = qdev_get_gpio_in(DEVICE(io), 18);
        p->request = qdev_get_gpio_in_named(s->spi, "request", 0);
        qdev_init_gpio_in_named_with_opaque(DEVICE(pci), north_input, p, "pin4", 1);
        qdev_connect_gpio_out_named(s->spi, "stimulus", 0,
                                    qdev_get_gpio_in_named(DEVICE(pci), "pin4", 0));
    }
    memory_region_init_ram(&s->mch, OBJECT(pci), "apl-mch", 32 * KiB, &error_fatal);
    regs = memory_region_get_ram_ptr(&s->mch);
    pci_set_long(regs + 0x6c80, 0xfed90001);
    pci_set_long(regs + 0x6c88, 0xfed64001);
    memory_region_add_subregion_overlap(get_system_memory(), 0xfed10000, &s->mch, 2);
    pci_set_long(pci->config + 0x48, 0xfed10001);
    pci_set_word(pci->config + 0x50, 0x2c0);
    pci_set_long(pci->config + 0xb0, 0x80800000);
    pci_set_long(pci->config + 0xb4, 0x80000000);
    pci_set_long(pci->config + 0xbc, 0x84800000);
    for (unsigned i = 0; i < G_N_ELEMENTS(communities); i++) {
        AplPads *p = &s->pads[i];
        p->count = communities[i].count;
        memory_region_init_io(&p->mmio, OBJECT(pci), &pads_ops, p,
                              communities[i].name, 4096);
        memory_region_add_subregion(get_system_memory(),
                                    0xd0000000u | (communities[i].port << 16), &p->mmio);
    }
}

static void bridge_exit(PCIDevice *pci)
{
    AplBridge *s = (AplBridge *)pci;
    for (unsigned i = 0; i < G_N_ELEMENTS(communities); i++) {
        memory_region_del_subregion(get_system_memory(), &s->pads[i].mmio);
    }
    memory_region_del_subregion(get_system_memory(), &s->mch);
}

static const Property bridge_props[] = {
    DEFINE_PROP_LINK("x-spi-test", AplBridge, spi, "apollo-spi1", DeviceState *),
    DEFINE_PROP_UINT32("x-lvds-lock-ms", AplBridge, lvds_lock_ms, 0),
};

static void bridge_init(ObjectClass *oc, const void *variant)
{
    device_class_set_props(DEVICE_CLASS(oc), bridge_props);
    PCIDeviceClass *pc = PCI_DEVICE_CLASS(oc);
    pc->class_id = PCI_CLASS_BRIDGE_HOST;
    pc->realize = bridge_realize;
    pc->exit = bridge_exit;
    pc->vendor_id = PCI_VENDOR_ID_INTEL;
    pc->device_id = 0x5af0;
    pc->revision = 0x0c;
}

static const TypeInfo gfx_types[] = {
    { .name = "apollo-host", .parent = TYPE_PCI_DEVICE,
      .instance_size = sizeof(AplBridge), .class_init = bridge_init,
      .interfaces = (const InterfaceInfo[]) {{ INTERFACE_CONVENTIONAL_PCI_DEVICE }, { }} },
    { .name = "apollo-505", .parent = TYPE_PCI_DEVICE,
      .instance_size = sizeof(AplGfx), .class_init = gfx_init, .class_data=(void *)0x5a84,
      .interfaces = (const InterfaceInfo[]) {{ INTERFACE_CONVENTIONAL_PCI_DEVICE }, { }} },
    { .name = "apollo-500", .parent = TYPE_PCI_DEVICE,
      .instance_size = sizeof(AplGfx), .class_init = gfx_init, .class_data=(void *)0x5a85,
      .interfaces = (const InterfaceInfo[]) {{ INTERFACE_CONVENTIONAL_PCI_DEVICE }, { }} },
};
DEFINE_TYPES(gfx_types)
