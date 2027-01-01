/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Broxton IPU4. Device discovery, independent power domains and timestamp
 * synchronization, ISYS IOMMUs and shared queues. An unknown MMIO request cannot complete
 * a capture. */
#include "qemu/osdep.h"
#include "qemu/module.h"
#include "qemu/units.h"
#include "qemu/timer.h"
#include "qapi/error.h"
#include "hw/core/irq.h"
#include "hw/core/qdev-properties.h"
#include "hw/intc/ioapic.h"
#include "hw/pci/pci_device.h"
#include <zlib.h>

enum {
    CSI_WIDTH = 1920, CSI_HEIGHT = 722, CSI_STRIDE = CSI_WIDTH * 4,
    CSI_BYTES = CSI_HEIGHT * CSI_STRIDE,
    CSI_BAND = 2 * CSI_STRIDE, CSI_HEADER = 24, CSI_PORT = 0x16c000,
    CSI_RASTER = CSI_BYTES - CSI_BAND, CSI_REFERENCE = 8,
    CSI_IRQ = 0x400, CSI_RX_IRQ = 0x500, CSI_STATUS = 0x408, CSI_CLEAR = 0x40c,
    IS_PORT4 = 1u << 11, IS_SW_IRQ = 1u << 30,
    IS_FREQ = 0x34, PS_FREQ = 0x38, POWER = 0x5c, FABRIC = 0x88,
    STATUS = 0x90, PENDING = 0x94, ENABLE = 0x98, CLEAR = 0x9c,
    SPC = 0x100000, DMEM = 0x108000, DMEM_SIZE = 0x1000,
    SP_START = 1 << 1, SP_RUN = 1 << 3, SP_IDLE = 1 << 5,
    SYSCOM_INIT = 0x57a7e000, SYSCOM_READY = 0x57a7e001, SYSCOM_CLOSED = 0x57a7e002,
    SYSCOM_NOP = 0x57a7f000, SYSCOM_CLOSE = 0x57a7f001, MAX_QUEUES = 32,
    IS_EDGE = 0x17c000, IS_MASK = 0x17c004, IS_STATUS = 0x17c008, IS_CLEAR = 0x17c00c,
    IS_ENABLE = 0x17c010, IS_LEVEL = 0x17c014, IS_SW = 0x17c414, IS_MUX = 0x17c418,
    IS_MMU = 0x1e0000, IS_MMU_AT = IS_MMU + 0x100, ZLW_SID = IS_MMU_AT + 0x100,
    ZLW_PRIO = IS_MMU_AT + 0x300, ZLW_FREE = ZLW_PRIO + 0x3c
};

typedef struct {
    uint32_t iova, slots, bytes, wr, rd;
} IpuQueue;

typedef struct {
    uint64_t handle, cookie;
    uint32_t iova;
    bool start;
} IpuBuffer;

typedef struct {
    PCIDevice pci;
    MemoryRegion mmio;
    uint32_t is_freq, ps_freq, fabric, enabled, status;
    uint32_t mmu[0x440 / 4];
    uint32_t sp[6], dmem[DMEM_SIZE / 4], edge, mask, irq, irqs, level, sw, mux;
    IpuQueue input[MAX_QUEUES], output[MAX_QUEUES];
    unsigned inputs, outputs;
    IpuBuffer buffers[8];
    unsigned queued;
    bool running, opened, streaming;
    uint32_t csi[0x518 / 4], last_seq;
    uint64_t start_us;
    bool video, carrier, direct, bgrx, full_video;
    uint8_t *raster;
    uint32_t raster_id, raster_crc;
    qemu_irq irq_pin;
    QEMUTimer *capture;
    int64_t capture_due_ms;
    unsigned missed_deadlines;
    unsigned frames, serviced, invalid;
    unsigned walks, faults, commands;
    unsigned accesses, unknown, repeats;
    uint32_t previous, last;
} AplIpu;

/* IPU4 uses two 1024-entry tables, with a 27-bit page frame number.
 * Both the scalar processor and the stream translator can use their
 * own root. Never interpret a missing translation as an identity map. */
static bool ipu_translate(AplIpu *s, bool stream, uint32_t iova, dma_addr_t *pa)
{
    uint32_t pfn = s->mmu[(stream ? 0x104 : 4) / 4];
    for (unsigned shift = 22; shift >= 12; shift -= 10) {
        dma_addr_t pos = ((uint64_t)pfn << 12) + 4 * ((iova >> shift) & 1023);
        uint32_t entry;
        if (!pfn || pfn >> 27 ||
            pci_dma_rw(&s->pci, pos, &entry, sizeof(entry), DMA_DIRECTION_TO_DEVICE,
                       (MemTxAttrs){ .memory = 1 }) != MEMTX_OK) {
            return false;
        }
        pfn = le32_to_cpu(entry);
    }
    if (!pfn || pfn >> 27) {
        return false;
    }
    *pa = ((uint64_t)pfn << 12) | (iova & 4095);
    return true;
}

static bool ipu_dma(AplIpu *s, bool stream, uint32_t iova, void *data, size_t length, bool write)
{
    uint8_t *p = data;
    if (length > (1ULL << 32) - iova) {
        return false;
    }
    while (length) {
        dma_addr_t pa;
        size_t n = MIN(length, 4096 - (iova & 4095));
        if (!ipu_translate(s, stream, iova, &pa) ||
            pci_dma_rw(&s->pci, pa, p, n,
                       write ? DMA_DIRECTION_FROM_DEVICE : DMA_DIRECTION_TO_DEVICE,
                       (MemTxAttrs){ .memory = 1 }) != MEMTX_OK) {
            return false;
        }
        length -= n;
        iova += n;
        p += n;
    }
    return true;
}

/* Intel IPU4 host/SP queue ABI. Only VIED addresses are device-visible.
 * The first eight bytes of each descriptor are opaque to the device. */
static bool ipu_queues(AplIpu *s, uint32_t ptr, unsigned count, IpuQueue *q,
                       bool *claimed, const char *name)
{
    if (!ptr || !count || count > MAX_QUEUES || (ptr & 3) ||
        (uint64_t)ptr + count * 32 > (1ULL << 32)) {
        return false;
    }
    for (unsigned i = 0; i < count; ++i, ++q, ptr += 32) {
        uint8_t record[32];
        if (!ipu_dma(s, false, ptr, record, sizeof(record), false)) {
            return false;
        }
        q->iova = ldl_le_p(record + 8);
        q->slots = ldl_le_p(record + 12);
        q->bytes = ldl_le_p(record + 16);
        q->wr = ldl_le_p(record + 20);
        q->rd = ldl_le_p(record + 24);
        fprintf(stderr, "APL queue %s%u iova=%08x slots=%u bytes=%u wr=%u rd=%u\n",
                name, i, q->iova, q->slots, q->bytes, q->wr, q->rd);
        if (!q->iova || q->slots < 2 || q->slots > 4096 || !q->bytes || q->bytes > 4096 ||
            (uint64_t)q->iova + q->slots * q->bytes > (1ULL << 32) ||
            q->wr < 4 || q->rd < 4 || q->wr == q->rd || q->wr >= G_N_ELEMENTS(s->dmem) ||
            q->rd >= G_N_ELEMENTS(s->dmem) || claimed[q->wr] || claimed[q->rd]) {
            return false;
        }
        claimed[q->wr] = claimed[q->rd] = true;
    }
    return true;
}

static bool ipu_syscom(AplIpu *s)
{
    uint8_t cfg[28];
    bool claimed[DMEM_SIZE / 4] = { false };
    if (!s->sp[1] || !s->sp[4] || !s->dmem[1] || s->dmem[2] != SYSCOM_INIT ||
        s->dmem[3] != SYSCOM_NOP || !ipu_dma(s, false, s->dmem[1], cfg, sizeof(cfg), false)) {
        return false;
    }
    uint32_t inputs = ldl_le_p(cfg + 4), outputs = ldl_le_p(cfg + 8);
    uint32_t in = ldl_le_p(cfg + 12), out = ldl_le_p(cfg + 16);
    fprintf(stderr, "APL syscom cfg=%08x inputs=%u outputs=%u in=%08x out=%08x"
            " specific=%08x size=%u\n", s->dmem[1], inputs, outputs, in, out,
            ldl_le_p(cfg + 20), ldl_le_p(cfg + 24));
    if (!ipu_queues(s, in, inputs, s->input, claimed, "in") ||
        !ipu_queues(s, out, outputs, s->output, claimed, "out")) {
        return false;
    }
    for (unsigned i = 4; i < G_N_ELEMENTS(s->dmem); ++i) {
        if (claimed[i]) {
            s->dmem[i] = 0;
        }
    }
    s->inputs = inputs;
    s->outputs = outputs;
    s->dmem[2] = SYSCOM_READY;
    return true;
}

static void ipu_update_irq(AplIpu *s)
{
    bool high = s->status & s->enabled;
    if (s->direct) {
        qemu_set_irq(s->irq_pin, high);
    } else {
        pci_set_irq(&s->pci, high);
    }
}

static void ipu_stop(AplIpu *s)
{
    s->running = false;
    s->opened = s->streaming = false;
    s->queued = 0;
    s->irq = 0;
    s->status &= ~1u;
    memset(s->csi, 0, sizeof(s->csi));
    ipu_update_irq(s);
    s->inputs = s->outputs = 0;
    s->dmem[2] = SYSCOM_CLOSED;
}

/* SW0088 uses stream 0 on CSI port 4 and a dedicated response queue.
 * A command ACK only transfers buffer ownership. PIN_DATA_READY requires
 * a subsequent DMA from an actual source. */
static bool ipu_stream_config(AplIpu *s, uint32_t ptr)
{
    uint8_t c[268];
    if (!ptr || !ipu_dma(s, false, ptr, c, sizeof(c), false)) {
        return false;
    }
    uint32_t width = ldl_le_p(c + 132), height = ldl_le_p(c + 136);
    uint32_t stride = ldl_le_p(c + 140);
    bool match = width == CSI_WIDTH && height == CSI_HEIGHT && stride == CSI_STRIDE &&
                 !ldl_le_p(c + 20) && !ldl_le_p(c + 24) &&
                 ldl_le_p(c + 28) == height && ldl_le_p(c + 32) == width &&
                 ldl_le_p(c + 84) == width && ldl_le_p(c + 88) == height &&
                 ldl_le_p(c + 92) == 0x00180024 && /* MIPI RGB888, 24 bits */
                 ldl_le_p(c + 148) == 0x1b030001 && /* RAW_SOC to RGBA888 */
                 c[256] == 1 && c[257] == 1 && c[262] == 4 && !c[263] && !c[264];
    if (s->commands <= 32) {
        fprintf(stderr, "APL ISYS config port=%u vc=%u pins=%u/%u width=%u height=%u"
                " stride=%u dt=%02x format=%u match=%u\n", c[262], c[263], c[256],
                c[257], width, height, stride, c[92], c[151], match);
    }
    return match;
}

static unsigned ipu_space(AplIpu *s)
{
    IpuQueue *q = &s->output[1];
    if (s->outputs < 2 || q->bytes != 64) {
        return 0;
    }
    unsigned wr = s->dmem[q->wr], rd = s->dmem[q->rd];
    if (wr >= q->slots || rd >= q->slots) {
        return 0;
    }
    return (rd + q->slots - wr - 1) % q->slots;
}

static bool ipu_response(AplIpu *s, uint8_t type, uint64_t handle,
                         const IpuBuffer *pin, uint64_t timestamp)
{
    IpuQueue *q = &s->output[1];
    uint8_t r[64] = { 0 };
    if (ipu_space(s) < (pin ? 2 : 1)) {
        return false;
    }
    unsigned wr = s->dmem[q->wr];
    stq_le_p(r, handle);
    if (pin) {
        stq_le_p(r + 8, pin->cookie);
        stl_le_p(r + 16, pin->iova);
    }
    stq_le_p(r + 48, timestamp);
    r[57] = type;
    if (!ipu_dma(s, false, q->iova + wr * sizeof(r), r, sizeof(r), true)) {
        ++s->faults;
        return false;
    }
    wr = (wr + 1) % q->slots;
    if (pin) {
        /* Commit PIN_READY and DONE together. A failed second DMA must
         * leave both slots invisible to the consumer, including on wrap. */
        memset(r + 8, 0, 12);
        r[57] = pin->start ? 11 : 12;
        if (!ipu_dma(s, false, q->iova + wr * sizeof(r), r, sizeof(r), true)) {
            ++s->faults;
            return false;
        }
        wr = (wr + 1) % q->slots;
    }
    s->dmem[q->wr] = wr;
    return true;
}

static uint64_t ipu_host_us(void)
{
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return (uint64_t)now.tv_sec * 1000000 + now.tv_nsec / 1000;
}

static void ipu_doorbell(AplIpu *s, unsigned index)
{
    IpuQueue *q = &s->input[1];
    if (s->inputs < 2 || s->outputs < 2 || q->bytes != 16 ||
        (index != q->wr && index != s->output[1].rd) ||
        s->dmem[q->wr] >= q->slots || s->dmem[q->rd] >= q->slots) {
        return;
    }
    while (s->dmem[q->rd] != s->dmem[q->wr] && ipu_space(s)) {
        uint32_t slot = s->dmem[q->rd];
        uint8_t cmd[16];
        if (!ipu_dma(s, false, q->iova + slot * 16, cmd, sizeof(cmd), false)) {
            ++s->faults;
            return;
        }
        unsigned kind = ldl_le_p(cmd + 12);
        uint32_t ptr = ldl_le_p(cmd + 8);
        uint64_t handle = ldq_le_p(cmd);
        IpuBuffer pin = { 0 };
        bool buffer = kind == 2 || kind == 3;
        bool valid = false;
        if (kind == 0 && !s->opened) {
            valid = ipu_stream_config(s, ptr);
        } else if (buffer && s->opened && s->streaming == (kind == 3)) {
            uint8_t payload[16];
            if (s->queued == G_N_ELEMENTS(s->buffers)) {
                return;
            }
            if (ptr && ipu_dma(s, false, ptr, payload, sizeof(payload), false)) {
                pin.cookie = ldq_le_p(payload);
                pin.iova = ldl_le_p(payload + 8);
                pin.handle = handle;
                pin.start = kind == 2;
                valid = pin.cookie && pin.iova && !(pin.iova & 3) &&
                        (uint64_t)pin.iova + CSI_BYTES <= (1ULL << 32);
                for (unsigned j = 0; j < s->queued; ++j) {
                    if (s->buffers[j].cookie == pin.cookie || s->buffers[j].iova == pin.iova) {
                        valid = false;
                    }
                }
            }
        } else if ((kind == 4 || kind == 5 || kind == 6) && s->opened) {
            valid = true;
        }
        if (++s->commands <= 32 || kind != 3 || is_power_of_2(s->commands)) {
            fprintf(stderr, "APL ISYS command n=%u queue=1 slot=%u type=%u handle=%" PRIx64
                    " ptr=%08x cookie=%" PRIx64 " iova=%08x valid=%u virtual_ms=%" PRId64
                    "\n", s->commands, slot, kind, handle, ptr, pin.cookie, pin.iova,
                    valid, qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL));
        }
        if (!valid || !ipu_response(s, kind, handle, NULL, 0)) {
            return;
        }
        s->dmem[q->rd] = (slot + 1) % q->slots;
        if (!kind) {
            s->opened = true;
        } else if (buffer) {
            if (!s->queued && s->commands <= 16) {
                dma_addr_t a = 0, b = 0;
                bool mapped = ipu_translate(s, true, pin.iova, &a) &&
                              ipu_translate(s, true, pin.iova + CSI_BYTES - 1, &b);
                fprintf(stderr, "APL ISYS range first=%" PRIx64 " last=%" PRIx64
                        " endpoints=%u\n", (uint64_t)a, (uint64_t)b, mapped);
            }
            s->buffers[s->queued++] = pin;
            if (pin.start) {
                /* The live link cannot replay a frame already transmitted
                 * when the receiver armed this stream. Source timestamps
                 * share the host monotonic clock, not the device TSC. */
                s->start_us = ipu_host_us();
                fprintf(stderr, "APL CSI start host_us=%" PRIu64 " after=%u virtual_ms=%" PRId64 "\n",
                        s->start_us, s->frames, qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL));
            }
            s->streaming = true;
        } else {
            s->opened = kind != 6;
            s->streaming = false;
            s->queued = 0;
        }
    }
}

static uint64_t ipu_tsc(void)
{
    return qemu_clock_get_us(QEMU_CLOCK_VIRTUAL) * 96ULL / 5; /* 19.2 MHz */
}

static void ipu_carrier(void *opaque, int pin, int level)
{
    AplIpu *s = opaque;
    s->carrier = level;
}

static bool ipu_csi_register(hwaddr offset)
{
    if (offset < CSI_PORT || offset >= CSI_PORT + 0x518) {
        return false;
    }
    unsigned r = offset - CSI_PORT;
    return r <= 8 || (r >= 0x2c && r <= 0x50) ||
           (r >= CSI_IRQ && r <= CSI_IRQ + 0x14) || r >= CSI_RX_IRQ;
}

static bool ipu_load_raster(AplIpu *s, const uint8_t *ref)
{
    uint32_t id = ldl_le_p(ref), crc = ldl_le_p(ref + 4);
    if (!id || id < s->raster_id) {
        return false;
    }
    if (s->raster && s->raster_id == id) {
        return crc == s->raster_crc;
    }
    /* Two atomic slots allow the publisher to prepare the next image
     * while we are still reading the previous pair of annotations. */
    int fd = open((id & 1) ? "csi-video-1.bin" : "csi-video-0.bin",
                  O_RDONLY | O_NONBLOCK | O_NOFOLLOW);
    if (fd < 0) {
        return false;
    }
    uint8_t header[CSI_REFERENCE];
    g_autofree uint8_t *pixels = g_malloc(CSI_RASTER + 1);
    bool ok = read(fd, header, sizeof(header)) == sizeof(header) &&
              !memcmp(header, ref, sizeof(header)) &&
              read(fd, pixels, CSI_RASTER + 1) == CSI_RASTER &&
              crc32(0, pixels, CSI_RASTER) == crc;
    close(fd);
    if (!ok) {
        return false;
    }
    g_free(s->raster);
    s->raster = g_steal_pointer(&pixels);
    s->raster_id = id;
    s->raster_crc = crc;
    return true;
}

static bool ipu_copy_frame(AplIpu *s, uint32_t iova, const uint8_t *band, bool present)
{
    /* The first 720 rows occupy exactly 1350 pages. A source without a
     * raster supplies black rows. Neither path touches display memory. */
    QEMU_BUILD_BUG_ON(CSI_RASTER % 4096);
    static const uint8_t blank[4096];
    dma_addr_t pages[(CSI_BYTES + 4095) / 4096];
    if (iova & 4095) {
        return false;
    }
    for (unsigned i = 0; i < G_N_ELEMENTS(pages); ++i) {
        if (!ipu_translate(s, true, iova + i * 4096, pages + i)) {
            return false;
        }
    }
    for (unsigned i = 0; i < G_N_ELEMENTS(pages); ++i) {
        unsigned offset = i * 4096, len = MIN(4096, CSI_BYTES - offset);
        const uint8_t *src = offset >= CSI_RASTER ? band + (offset - CSI_RASTER) :
                             present ? s->raster + offset : blank;
        if (pci_dma_rw(&s->pci, pages[i], (void *)src, len, DMA_DIRECTION_FROM_DEVICE,
                       (MemTxAttrs){ .memory = 1 }) != MEMTX_OK) {
            return false;
        }
    }
    uint8_t check[CSI_BAND];
    if (s->full_video) {
        for (unsigned i = 0; i < CSI_RASTER / 4096; ++i) {
            if (pci_dma_rw(&s->pci, pages[i], check, 4096, DMA_DIRECTION_TO_DEVICE,
                           (MemTxAttrs){ .memory = 1 }) != MEMTX_OK ||
                memcmp(check, present ? s->raster + i * 4096 : blank, 4096)) {
                return false;
            }
        }
    }
    return ipu_dma(s, true, iova + CSI_BYTES - CSI_BAND, check, CSI_BAND, false) &&
           !memcmp(check, band, CSI_BAND);
}

static void ipu_capture(void *opaque)
{
    AplIpu *s = opaque;
    uint8_t packet[CSI_HEADER + CSI_BAND + CSI_REFERENCE + 1];
    int64_t now = qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL);
    int64_t late = MAX(INT64_C(0), now - s->capture_due_ms);
    s->capture_due_ms = now + 10;
    timer_mod(s->capture, s->capture_due_ms);
    if (s->streaming && late >= 120) {
        fprintf(stderr, "APL CSI late host_us=%" PRIu64 " virtual_ms=%" PRId64
                " late_ms=%" PRId64 " after=%u queued=%u irq=%08x status=%08x"
                " carrier=%u running=%u csi=%u space=%u count=%u\n",
                ipu_host_us(), now, late, s->frames, s->queued, s->irq, s->status,
                s->carrier, s->running, !!(s->csi[0] & 1), ipu_space(s), ++s->missed_deadlines);
    }
    if (!s->carrier || !s->running || !s->streaming || !s->queued ||
        !(s->csi[0] & 1) || s->csi[1] != 4 || (s->status & 1) || s->irq ||
        ipu_space(s) < 2) {
        return;
    }
    int fd = open("csi.bin", O_RDONLY | O_NONBLOCK | O_NOFOLLOW);
    if (fd < 0) {
        return;
    }
    ssize_t n = read(fd, packet, sizeof(packet));
    close(fd);
    if (n != CSI_HEADER + CSI_BAND + (s->full_video ? CSI_REFERENCE : 0) ||
        memcmp(packet, s->full_video ? "J285CSI2" : "J285CSI1", 8)) {
        ++s->invalid;
        return;
    }
    uint32_t seq = ldl_le_p(packet + 8), crc = ldl_le_p(packet + 12);
    uint64_t issued = ldq_le_p(packet + 16);
    uint64_t host = ipu_host_us();
    if (seq <= s->last_seq || issued < s->start_us ||
        host < issued || host - issued > 2500000) {
        return;
    }
    const uint8_t *ref = packet + CSI_HEADER + CSI_BAND;
    bool present = s->full_video && ldq_le_p(ref);
    if (crc32(0, packet + CSI_HEADER, CSI_BAND) != crc ||
        (present && !ipu_load_raster(s, ref))) {
        ++s->invalid;
        return;
    }
    IpuBuffer pin = s->buffers[0];
    uint64_t stamp = ipu_tsc();
    /* The receiver's packed RGB888 stream is written as little-endian
     * 0x00RRGGBB on the observed path. SW0088 normalizes R and B in the
     * two trailing rows before looking up the application identifiers. */
    if (s->bgrx) {
        for (unsigned i = CSI_HEADER; i < CSI_HEADER + CSI_BAND; i += 4) {
            uint8_t red = packet[i];
            packet[i] = packet[i + 2];
            packet[i + 2] = red;
        }
    }
    if (!ipu_copy_frame(s, pin.iova, packet + CSI_HEADER, present)) {
        if (++s->faults <= 4) {
            fprintf(stderr, "APL CSI fault seq=%u iova=%08x\n", seq, pin.iova);
        }
        return;
    }
    if (!ipu_response(s, 7, pin.handle, &pin, stamp)) {
        return;
    }
    s->last_seq = seq;
    ++s->frames;
    --s->queued;
    memmove(s->buffers, s->buffers + 1, s->queued * sizeof(*s->buffers));
    /* One frame, VC0 start/end plus ISYS queue notification. */
    uint32_t events = 3 & s->csi[0x404 / 4] & s->csi[0x410 / 4];
    s->csi[CSI_STATUS / 4] |= events;
    s->irq |= ((events ? IS_PORT4 : 0) | IS_SW_IRQ) & s->mask & s->irqs;
    if (s->irq) {
        s->status |= 1;
    }
    fprintf(stderr, "APL CSI frame=%u seq=%u host_us=%" PRIu64 " tsc=%" PRIu64
            " cookie=%" PRIx64 " iova=%08x bytes=%u band=%08x queued=%u irq=%08x"
            " line=%u serviced=%u faults=%u invalid=%u bgrx=%u dma_crc=%08x"
            " virtual_ms=%" PRId64 " late_ms=%" PRId64
            " video_id=%u video_crc=%08x video_bytes=%u\n",
            s->frames, seq, host, stamp,
            pin.cookie, pin.iova, CSI_BYTES, crc, s->queued, s->irq,
            s->pci.config[PCI_INTERRUPT_LINE], s->serviced, s->faults, s->invalid,
            s->bgrx, (unsigned)crc32(0, packet + CSI_HEADER, CSI_BAND), now, late,
            present ? s->raster_id : 0, present ? s->raster_crc : 0, present ? CSI_RASTER : 0);
    ipu_update_irq(s);
    fprintf(stderr, "APL CSI asserted host_us=%" PRIu64 " seq=%u high=%u\n",
            ipu_host_us(), s->last_seq, !!(s->status & s->enabled));
}

static bool ipu_mmu_reg(hwaddr reg)
{
    if (reg == IS_MMU || reg == IS_MMU + 4 || reg == IS_MMU + 8 ||
        reg == ZLW_PRIO || (reg >= IS_MMU_AT && reg < IS_MMU_AT + 0x8c)) {
        return true;
    }
    return reg >= ZLW_SID && reg < ZLW_PRIO && (reg & 31) <= 16;
}

static void ipu_mmu_write(AplIpu *s, hwaddr reg, uint32_t value)
{
    if (reg == IS_MMU || reg == IS_MMU_AT) {
        /* There is no persistent TLB. Every transaction walks guest RAM. */
        return;
    }
    if (reg >= ZLW_SID && reg < ZLW_PRIO && (reg & 31) == 12) {
        dma_addr_t pa = 0;
        unsigned sid = (reg - ZLW_SID) / 32;
        bool ok = ipu_translate(s, true, value, &pa);
        ++s->walks;
        s->faults += !ok;
        if (s->walks <= 4 || is_power_of_2(s->walks) || (!ok && s->faults <= 4)) {
            fprintf(stderr, "APL ZLW sid=%u iova=%08x pa=%" PRIx64
                    " walks=%u faults=%u\n", sid, value, (uint64_t)pa,
                    s->walks, s->faults);
        }
        return;
    }
    s->mmu[(reg - IS_MMU) / 4] = value;
}

static void ipu_access(AplIpu *s, hwaddr offset, uint32_t value, bool write, bool known)
{
    uint32_t key = offset | write;
    ++s->accesses;
    s->unknown += !known;
    if (s->accesses > 1 && s->previous == key && s->last == value) {
        ++s->repeats;
        if (s->repeats > 2 && !is_power_of_2(s->repeats)) {
            return;
        }
    } else {
        s->repeats = 0;
        s->previous = key;
        s->last = value;
    }
    if (s->accesses <= 512 || (!known && s->unknown <= 64) || is_power_of_2(s->accesses)) {
        fprintf(stderr, "APL IPU %c reg=%06x value=%08x known=%u n=%u unknown=%u virtual_ms=%"
                PRId64 "\n", write ? 'W' : 'R', (unsigned)offset, value, known,
                s->accesses, s->unknown, qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL));
    }
}

static uint64_t ipu_read(void *opaque, hwaddr offset, unsigned size)
{
    AplIpu *s = opaque;
    uint32_t value = 0;
    bool known = true;
    switch (offset) {
    case IS_FREQ: value = s->is_freq; break;
    case PS_FREQ: value = s->ps_freq; break;
    case FABRIC: value = s->fabric; break;
    case POWER:
        value = 3;
        if (s->is_freq & (1u << 31)) {
            value |= 10u << 20;
        }
        if (s->ps_freq & (1u << 31)) {
            value |= 15u << 24;
        }
        if (s->fabric & 1) {
            value |= 2u << 12;
        }
        break;
    case STATUS: value = s->status; break;
    case PENDING: value = s->status & s->enabled; break;
    case ENABLE: value = s->enabled; break;
    case 0x164: value = ipu_tsc(); break;
    case 0x168: value = ipu_tsc() >> 32; break;
    case SPC:
        if (s->is_freq & (1u << 31)) {
            value = s->running ? SP_RUN : SP_IDLE;
        }
        break;
    case SPC + 4: case SPC + 0x10: case SPC + 0x14:
        value = s->sp[(offset - SPC) / 4];
        break;
    case IS_EDGE: value = s->edge; break;
    case IS_MASK: value = s->mask; break;
    case IS_STATUS: value = s->irq; break;
    case IS_ENABLE: value = s->irqs; break;
    case IS_LEVEL: value = s->level; break;
    case IS_SW: value = s->sw; break;
    case IS_MUX: value = s->mux; break;
    case ZLW_FREE:
        /* Zero-length writes retire synchronously, both FIFO slots are free. */
        value = (s->is_freq & (1u << 31)) ? 2 : 0;
        break;
    default:
        if (ipu_csi_register(offset)) {
            value = s->csi[(offset - CSI_PORT) / 4];
            break;
        }
        if (offset >= DMEM && offset < DMEM + DMEM_SIZE) {
            value = s->dmem[(offset - DMEM) / 4];
            break;
        }
        known = ipu_mmu_reg(offset);
        if (known) {
            value = s->mmu[(offset - IS_MMU) / 4];
        }
        break;
    }
    ipu_access(s, offset, value, false, known);
    return value;
}

static void ipu_write(void *opaque, hwaddr offset, uint64_t value, unsigned size)
{
    AplIpu *s = opaque;
    bool known = true;
    switch (offset) {
    case IS_FREQ:
        s->is_freq = value;
        if (!(value & (1u << 31)) && s->running) {
            ipu_stop(s);
        }
        break;
    case PS_FREQ: s->ps_freq = value; break;
    case FABRIC: s->fabric = value; break;
    case ENABLE: s->enabled = value; break;
    case CLEAR:
        if (s->status & value & 1) {
            ++s->serviced;
            fprintf(stderr, "APL CSI ack host_us=%" PRIu64 " seq=%u\n",
                    ipu_host_us(), s->last_seq);
        }
        s->status &= ~value;
        break;
    case SPC:
        if ((value & (SP_START | SP_RUN)) == (SP_START | SP_RUN) &&
            (s->is_freq & (1u << 31)) && !s->running) {
            s->running = ipu_syscom(s);
            fprintf(stderr, "APL syscom running=%u walks=%u faults=%u\n",
                    s->running, s->walks, s->faults);
        }
        break;
    case SPC + 4: case SPC + 0x10: case SPC + 0x14:
        s->sp[(offset - SPC) / 4] = value;
        break;
    case IS_EDGE: s->edge = value; break;
    case IS_MASK: s->mask = value; break;
    case IS_CLEAR:
        if (s->irq & value) {
            fprintf(stderr, "APL CSI is_ack host_us=%" PRIu64 " seq=%u irq=%08x\n",
                    ipu_host_us(), s->last_seq, (unsigned)(s->irq & value));
        }
        s->irq &= ~value;
        break;
    case IS_ENABLE: s->irqs = value; break;
    case IS_LEVEL: s->level = value; break;
    case IS_SW: s->sw = value; break;
    case IS_MUX: s->mux = value; break;
    default:
        if (ipu_csi_register(offset)) {
            unsigned reg = offset - CSI_PORT;
            if (reg == CSI_CLEAR || reg == CSI_RX_IRQ + 12) {
                s->csi[(reg - 4) / 4] &= ~value;
            } else if (reg != CSI_STATUS && reg != CSI_RX_IRQ + 8) {
                s->csi[reg / 4] = value;
            }
            break;
        }
        if (offset >= DMEM && offset < DMEM + DMEM_SIZE) {
            uint32_t index = (offset - DMEM) / 4;
            s->dmem[index] = value;
            if (s->running && index == 3 && value == SYSCOM_CLOSE) {
                ipu_stop(s);
            } else if (s->running && index >= 4) {
                ipu_doorbell(s, index);
            }
            break;
        }
        known = ipu_mmu_reg(offset);
        if (known) {
            ipu_mmu_write(s, offset, value);
        }
        break;
    }
    if (offset == ENABLE || offset == CLEAR) {
        ipu_update_irq(s);
    }
    ipu_access(s, offset, value, true, known);
}

static const MemoryRegionOps ipu_ops = {
    .read = ipu_read, .write = ipu_write, .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4 },
};

static void ipu_realize(PCIDevice *pci, Error **errp)
{
    AplIpu *s = (AplIpu *)pci;
    if (s->full_video && (!s->video || !s->bgrx)) {
        error_setg(errp, "Full CSI video requires BGRX input");
        return;
    }
    if (s->direct) {
        /* Dedicated test line. Avoid both the shared firmware IRQ 11
         * and the LPSS receiver already attached to GSI 23. */
        Object *io = object_resolve_path_type("", TYPE_IOAPIC, NULL);
        if (!io || pci->devfn != PCI_DEVFN(3, 0)) {
            error_setg(errp, "IPU direct routing requires IOAPIC and PCI 03.0");
            return;
        }
        s->irq_pin = qdev_get_gpio_in(DEVICE(io), 21);
        pci->config[PCI_INTERRUPT_LINE] = 21;
        pci->wmask[PCI_INTERRUPT_LINE] = 0;
    }
    if (s->video) {
        Object *receiver = object_resolve_path_type("", "apollo-ub940", NULL);
        if (!receiver) {
            error_setg(errp, "CSI input requires one UB940 receiver");
            return;
        }
        qdev_init_gpio_in_named(DEVICE(pci), ipu_carrier, "csi-enable", 1);
        qdev_connect_gpio_out_named(DEVICE(receiver), "csi-enable", 0,
                                    qdev_get_gpio_in_named(DEVICE(pci), "csi-enable", 0));
        s->capture = timer_new_ms(QEMU_CLOCK_VIRTUAL, ipu_capture, s);
        s->capture_due_ms = qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL) + 10;
        timer_mod(s->capture, s->capture_due_ms);
    }
    pci->config[PCI_INTERRUPT_PIN] = 1;
    memory_region_init_io(&s->mmio, OBJECT(pci), &ipu_ops, s, "apollo-ipu4", 16 * MiB);
    pci_register_bar(pci, 0, PCI_BASE_ADDRESS_SPACE_MEMORY | PCI_BASE_ADDRESS_MEM_TYPE_64,
                     &s->mmio);
}

static void ipu_exit(PCIDevice *pci)
{
    AplIpu *s = (AplIpu *)pci;
    if (s->direct) {
        qemu_set_irq(s->irq_pin, 0);
    }
    if (s->capture) {
        timer_free(s->capture);
    }
    g_free(s->raster);
}

static const Property ipu_props[] = {
    DEFINE_PROP_BOOL("x-csi-input", AplIpu, video, false),
    DEFINE_PROP_BOOL("x-ipu-gsi21", AplIpu, direct, false),
    DEFINE_PROP_BOOL("x-csi-bgrx", AplIpu, bgrx, false),
    DEFINE_PROP_BOOL("x-csi-video", AplIpu, full_video, false),
};

static void ipu_init(ObjectClass *oc, const void *variant)
{
    PCIDeviceClass *pc = PCI_DEVICE_CLASS(oc);
    device_class_set_props(DEVICE_CLASS(oc), ipu_props);
    pc->realize = ipu_realize;
    pc->exit = ipu_exit;
    pc->class_id = PCI_CLASS_MULTIMEDIA_OTHER;
    pc->vendor_id = PCI_VENDOR_ID_INTEL;
    pc->device_id = 0x5a88;
    pc->revision = 0x0b;
}

static const TypeInfo ipu_types[] = {
    { .name = "apollo-ipu4", .parent = TYPE_PCI_DEVICE,
      .instance_size = sizeof(AplIpu), .class_init = ipu_init,
      .interfaces = (const InterfaceInfo[]) {{ INTERFACE_CONVENTIONAL_PCI_DEVICE }, { }} },
};
DEFINE_TYPES(ipu_types)
