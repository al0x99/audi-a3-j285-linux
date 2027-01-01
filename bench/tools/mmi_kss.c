/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Bounded Cortex-R5F application bench for J285 SW0088.
 * The ROM handoff, clocks and peripheral subset are a model. No boot ROM,
 * external buses, cluster peer, display surface or persistent storage.
 */
#include "qemu/osdep.h"
#include "qemu/units.h"
#include "qemu/timer.h"
#include "qapi/error.h"
#include "qemu/error-report.h"
#include "hw/arm/machines-qom.h"
#include "hw/core/boards.h"
#include "hw/core/irq.h"
#include "hw/core/loader.h"
#include "system/address-spaces.h"
#include "system/reset.h"
#include "system/runstate.h"
#include "target/arm/cpu.h"
#include "target/arm/cpregs.h"

#define APP_BASE 0x01a00020u
#define APP_BYTES 3044080
#define DTCM_BASE 0x04000000u
#define SRAM_BASE 0x02000000u
#define BACKUP_BASE 0x0e800000u
#define SRAM_IF 0xb0108000u
#define SWDT 0xb0308000u
#define IRC 0xb0400000u
#define DMA_NMI 13u
#define TCRAM 0xb0410000u
#define TCFLASH 0xb0411000u
#define SYSC 0xb0600000u
#define SYSC1 0xb0300000u
#define CLOCKS 0xb0600600u
#define RUN_MODE 1u
#define RUN_DONE (1u << 4)
#define RUN_BUSY (1u << 6)
#define MAIN_CLK_NS 125 /* Nominal 8 MHz main oscillator for this bench. */
#define HWDT 0xb060c000u
#define BACKUP_IF 0xb0680000u
#define PRESCALER 0xb0688c00u
#define DMA0 0xb4700000u
#define DMAC_MPU 0xb4710000u
#define MFS 0xb4800000u
#define MFS_IDLE 3u /* TDRE and TBI. RX never receives a byte on this bench. */
#define FRT 0xb4820000u
#define FRT_STOP (1u << 6)
#define FRT_COMPARE (1u << 9)
#define PPU 0xb4750000u
#define EXCFG 0xfffefc00u

/* Ranges from the S6J3300 series manual, 002-10185. Within a group of
 * repeated peripherals each 1 KiB channel has a separate PPU index. */
typedef struct {
    uint32_t base, size;
    int ppu;
    bool channels;
} Mapping;

static const Mapping layout[] = {
    {SRAM_IF, 0x100, 2},
    {0xb0300000, 0x8000, -1}, /* SYSC1 */
    {SWDT, 0x400, -1},
    {IRC, 0x8000, 21},        /* IRC */
    {0xb0408000, 0x8000, 19}, /* TPU */
    {TCRAM, 0x1000, 16},
    {TCFLASH, 0x1000, 17},
    {0xb0412000, 0x100, 18},
    {SYSC, 0x400, 51},
    {0xb0600400, 0x80, 34},
    {0xb0600480, 0x80, 33},
    {0xb0600500, 0x100, 35},
    {0xb0600600, 0x200, 36},
    {0xb0600800, 0x400, 55},
    {HWDT, 0x400, 52},
    {0xb0618000, 0x400, 32},
    {0xb0620000, 0x20000, 53},
    {0xb0640000, 0x1000, 364}, /* indicator PWM */
    {0xb0641000, 0x1000, 365}, /* LCDE */
    {BACKUP_IF, 0x400, 50},
    {0xb0688000, 0x800, 37, true},
    {0xb0688800, 0x400, 42},
    {PRESCALER, 0x400, 43}, /* local prescaler registers */
    {0xb068c000, 0x400, 43},
    {0xb0690000, 0xc00, 39, true},
    {0xb06a8000, 0xc00, 44, true},
    /* Local register storage only, no bus and no RX/TX engine. */
    {0xb06c0000, 0x10000, 47},
    {0xb06d0000, 0x10000, 48},
    {DMA0, 0x4000, 64},
    {DMAC_MPU, 0x1000, 66},
    {0xb4738000, 0x8000, 74}, /* GPIO, PPC, RIC */
    {0xb4740000, 0x8000, 75},
    {0xb4748000, 0x8000, 76},
    {PPU, 0x8000, -1},
    {MFS, 0x2000, 176, true}, /* MFS */
    {0xb4808000, 0x3000, 88, true},
    {0xb4810000, 0x800, 128, true},
    {FRT, 0x1400, 208, true},
    {0xb4828000, 0x2000, 224, true},
    {0xb4846000, 0x2000, 290, true},
    {0xb4888000, 0x3000, 100, true},
    {0xb4890000, 0x800, 144, true},
    {0xb48c0000, 0x800, 330, true}, /* ADC12B */
    {0xb8000800, 0x400, 300},
    {0xb8008400, 0x400, 295},
    {EXCFG, 0x400, -1},
};

typedef struct Kss Kss;

typedef struct {
    Kss *board;
    const Mapping *map;
    MemoryRegion mmio, bits;
    uint8_t *regs;
    bool config_written;
} Bank;

typedef struct {
    Bank *bank;
    QEMUTimer *timer;
    int64_t start;
    unsigned hz;
    uint32_t services;
    bool active, first;
} Watchdog;

struct Kss {
    CPUState *cpu;
    qemu_irq fiq;
    MemoryRegion nmi_vector;
    uint8_t *irc, *mpu;
    unsigned nmi, nmi_count, eoi;
    uint32_t entry;
    bool handoff, use_regions;
    uint8_t regions[16 * 12];
    MemoryRegion check, check_tcm, work, mirror[2], dtcm_test, sram_test;
    unsigned corrected, work_corrected, prefetch, undefined;
    unsigned data_faults, dmac_faults;
    uint32_t atcm_events, btcm_events, sram_events, backup_events, mfs_reads;
    uint32_t mfs_status_reads, mfs_data_writes;
    uint32_t last_dfar, unmapped;
    bool unmapped_write, nmi_written;
    uint32_t first_ifar, first_ifsr;
    Bank *work_bank;
    uint32_t sactlr, adfsr, cflr;
    MemoryRegion *tcm, alias, flash, flash_tcm, vectors, sram, backup;
    Bank banks[G_N_ELEMENTS(layout)];
    Watchdog watchdog[2];
    QEMUTimer *limit;
    Bank *sysc, *sysc1, *clocks;
    QEMUTimer *profile;
    unsigned profile_count, gear_count;
    int64_t gear_end[8];
    int64_t epoch_half_ns[5];
    uint32_t matches;
    uint8_t *ppu;
    uint32_t dma, errors, svc, denied, lcd, mfs, swaps;
    uint32_t last, last_write, flash_events;
    bool stopped, reset_enabled, dmac_configured;
};

static uint32_t reg_load(const uint8_t *p, unsigned size)
{
    return size == 1 ? p[0] : size == 2 ? lduw_le_p(p) : ldl_le_p(p);
}

static void reg_store(uint8_t *p, unsigned size, uint32_t v)
{
    if (size == 1) {
        *p = v;
    } else if (size == 2) {
        stw_le_p(p, v);
    } else {
        stl_le_p(p, v);
    }
}

static void finish(Kss *s, const char *reason)
{
    if (s->stopped) {
        return;
    }
    s->stopped = true;
    fprintf(
        stderr,
        "KSS stop=%s clock_ns=%" PRId64 " entry=%08x pc=%08x handoff=%u "
        "dma=%u dma_faults=%u errors=%u nmi=%u eoi=%u vectors=%u svc=%u aborts=%u "
        "denied=%u prefetch=%u ifar=%08x ifsr=%08x undefined=%u dfar=%08x "
        "unmapped=%08x unmapped_write=%u "
        "lcde_writes=%u mfs_writes=%u mfs_reads=%u mfs_status=%u mfs_tx=%u flash_events=%u "
        "corrected=%u wflash=%u atcm=%u btcm=%u sram=%u backup=%u "
        "profiles=%u gears=%u matches=%u hwdt=%u swdt=%u "
        "last=%08x write=%08x\n",
        reason, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL), s->entry,
        ARM_CPU(s->cpu)->env.regs[15], s->handoff, s->dma, s->dmac_faults, s->errors,
        s->nmi_count, s->eoi, s->swaps, s->svc, s->data_faults, s->denied, s->prefetch,
        s->first_ifar, s->first_ifsr, s->undefined, s->last_dfar, s->unmapped,
        s->unmapped_write, s->lcd, s->mfs, s->mfs_reads, s->mfs_status_reads,
        s->mfs_data_writes, s->flash_events, s->corrected, s->work_corrected, s->atcm_events,
        s->btcm_events, s->sram_events, s->backup_events, s->profile_count, s->gear_count,
        s->matches, s->watchdog[0].services, s->watchdog[1].services, s->last, s->last_write);
    qemu_system_shutdown_request(SHUTDOWN_CAUSE_GUEST_SHUTDOWN);
}

/* A fault on the exception vector can prevent icount from advancing.
 * Count at exception entry, including failed vector fetches. */
static void exception_entry(ARMCPU *cpu, void *opaque)
{
    Kss *s = opaque;
    CPUARMState *env = &cpu->env;
    if (s->cpu->exception_index == EXCP_PREFETCH_ABORT) {
        if (s->prefetch++ == 0) {
            s->first_ifar = env->exception.vaddress;
            s->first_ifsr = env->exception.fsr;
        }
        if (s->prefetch >= 12) {
            finish(s, "instruction-abort-limit");
        }
    } else if (s->cpu->exception_index == EXCP_SWI) {
        s->svc++;
    } else if (s->cpu->exception_index == EXCP_UDEF) {
        if (++s->undefined >= 12) {
            finish(s, "undefined-limit");
        }
    } else if (s->cpu->exception_index == EXCP_DATA_ABORT) {
        s->last_dfar = env->exception.vaddress;
        if (!s->unmapped) {
            MemoryRegionSection area =
                memory_region_find(get_system_memory(), s->last_dfar, 1);
            if (!area.mr) {
                s->unmapped = s->last_dfar;
                s->unmapped_write = (env->exception.fsr & (1u << 11)) != 0;
            } else {
                memory_region_unref(area.mr);
            }
        }
        if (++s->data_faults >= 512) {
            finish(s, "data-abort-limit");
        }
    }
}

static void time_limit(void *opaque)
{
    finish(opaque, "observation-limit");
}

static uint8_t *ram_range(Kss *s, uint32_t addr, uint32_t size)
{
    MemoryRegion *mr;
    uint32_t base;

    if (addr >= BACKUP_BASE) {
        mr = &s->backup;
        base = BACKUP_BASE;
    } else if (addr >= DTCM_BASE) {
        mr = s->tcm;
        base = DTCM_BASE;
    } else if (addr >= SRAM_BASE) {
        mr = &s->sram;
        base = SRAM_BASE;
    } else {
        return NULL;
    }
    if ((uint64_t)(addr - base) + size > memory_region_size(mr)) {
        return NULL;
    }
    return (uint8_t *)memory_region_get_ram_ptr(mr) + (addr - base);
}

/* 002-07884 ch. 27. Model the 16 software channels synchronously. An
 * accepted request is complete before the next register transaction. */
#define DMAC_CHANNELS 16u
#define DMAC_STRIDE 64u
#define DMAC_GLOBAL 0x1000
#define DMAC_DONE (1u << 31)
#define DMAC_ERROR (1u << 30)
#define DMAC_READY (1u << 25)
#define DMAC_STATUS (7u << 16)

static bool dma_ready(const Bank *b, const uint8_t *d)
{
    /* DE set, DH clear, channel enabled, not paused, software mode. */
    return (b->regs[DMAC_GLOBAL + 3] & 0x84) == 0x80 && (d[3] & 0xd8) == 0x80;
}

static void dma_result(Bank *b, unsigned ch, unsigned status)
{
    uint8_t *r = b->regs;
    uint8_t *d = r + ch * DMAC_STRIDE;
    bool ok = status == 5;
    uint8_t *irq = r + DMAC_GLOBAL + (ok ? 4 : 12);
    uint32_t ctrl = ldl_le_p(d + 4) & ~DMAC_STATUS;

    stl_le_p(d + 4, ctrl | (status << 16) | (ok ? DMAC_DONE : DMAC_ERROR));
    stl_le_p(irq, ldl_le_p(irq) | (1u << ch));
}

/* Only the observed RAM initialization operations. Transfer width, number
 * of blocks and beats per block are independent. The unpopulated ROM is
 * modeled as one block of zeroes for the startup fill operation. */
static bool dma_transfer(Kss *s, uint8_t *d)
{
    uint32_t a = ldl_le_p(d), b = ldl_le_p(d + 4);
    uint32_t src = ldl_le_p(d + 8), dst = ldl_le_p(d + 12);
    uint32_t width = 1u << ((b >> 26) & 3);
    uint32_t block = (1 + ((a >> 20) & 15)) * width;
    uint32_t len = ((a & 0xffff) + 1) * block;
    bool fixed = d[21] == 0x80;
    uint8_t *out = ram_range(s, dst, fixed ? width : len);

    if (!out || !(b & (1u << 28)) || (a & (1u << 26)) || (b & (3u << 19)) ||
        ((src | dst) & (width - 1))) {
        return false;
    }
    if (d[23] == 0x10 && d[21] == 0 && src == 0xffff3c00) {
        memset(out, 0, len);
        stl_le_p(d + 24, src + block);
        stl_le_p(d + 28, dst + len);
    } else if (d[23] == 0 && fixed) {
        uint8_t *in = ram_range(s, src, len);
        if (!in) {
            return false;
        }
        for (unsigned i = 0; i < len; i += width) {
            memmove(out, in + i, width);
        }
        stl_le_p(d + 24, src + len);
        stl_le_p(d + 28, dst);
    } else {
        return false;
    }
    return true;
}

/* 002-07884 ch. 29. The two banks of eight regions have a 128-byte
 * granularity. Resolve overlaps in decreasing region number. */
static unsigned dma_region(unsigned i)
{
    return 0x10 + (i / 8) * 0x100 + (i % 8) * 12;
}

static bool dma_denied(Kss *s, uint32_t addr, bool write, bool privileged)
{
    uint8_t permissions = s->mpu[3] & 7;
    for (int i = 15; i >= 0; --i) {
        uint8_t *r = s->mpu + dma_region(i);
        if ((r[0] & 1) && addr >= ldl_le_p(r + 4) && addr <= ldl_le_p(r + 8)) {
            permissions = r[1] & 7;
            break;
        }
    }
    switch (permissions) {
    case 1:
        return !privileged;
    case 2:
        return !privileged && write;
    case 3:
    case 7:
        return false;
    case 5:
        return !privileged || write;
    case 6:
        return write;
    default:
        return true;
    }
}

static void dma_mpu_write(Bank *b, unsigned off, uint32_t v, unsigned size)
{
    Kss *s = b->board;
    uint8_t *r = b->regs;
    unsigned word = off & ~3u;
    if (word == 0x70) {
        b->config_written = size == 4 && off == 0x70 && v == 0xaccabb56;
        r[1] = (r[1] & ~1) | !b->config_written;
        return;
    }
    if (!b->config_written) {
        return;
    }
    if (word == 0) {
        uint32_t old = ldl_le_p(r);
        uint32_t mask = size == 4 ? UINT32_MAX : ((1u << (size * 8)) - 1);
        mask <<= (off & 3) * 8;
        v <<= (off & 3) * 8;
        if (v & 2) {
            old &= ~1u;
        }
        mask &= s->dmac_configured ? 0x20000 : 0x07021800;
        uint32_t next = (old & ~mask) | (v & mask);
        s->dmac_configured = (next & 0x20000) != 0;
        stl_le_p(r, (next & ~0x10000u) | (s->dmac_configured << 16));
        return;
    }
    if (word == 4 && off == 4 && !s->nmi_written) {
        r[4] = v & 1;
        s->nmi_written = true;
        return;
    }
    for (unsigned i = 0; i < 16; ++i) {
        unsigned base = dma_region(i);
        if (off < base || off >= base + 12) {
            continue;
        }
        bool active = s->dmac_configured && (r[base] & 1);
        if (word == base) {
            uint8_t rights = r[base + 1];
            reg_store(r + off, size, v);
            if (active) {
                r[base + 1] = rights;
            }
            stl_le_p(r + base, (r[base + 1] & 7) << 8 | ((r[base] & 2) ? 3 : 0));
        } else if (!active) {
            reg_store(r + off, size, v);
            r[base + 4] &= 0x80;
            r[base + 8] |= 0x7f;
        }
        return;
    }
}

/* 002-10185 ch. 8. Report the first denied bus access. The guest supplies
 * its own handler and acknowledges the non-maskable interrupt in the IRC. */
static void dma_fault(Kss *s, uint32_t addr, bool write, bool privileged)
{
    s->dmac_faults++;
    if (!(s->mpu[0] & 1)) {
        s->mpu[0] |= 1;
        stl_le_p(s->mpu + 8, (privileged << 1) | write);
        stl_le_p(s->mpu + 12, addr);
    }
    if (s->mpu[4] & 1) {
        s->nmi = DMA_NMI;
        qemu_set_irq(s->fiq, 1);
    }
}

/* Read-only literal for the missing high-vector handler. */
static uint64_t nmi_dispatch(void *opaque, hwaddr off, unsigned size)
{
    Kss *s = opaque;
    uint32_t vector = ldl_le_p(s->irc + 0x10 + 4 * s->nmi);
    if (!s->nmi || !vector || ++s->nmi_count > 64) {
        finish(s, "unhandled-nmi");
        return 0;
    }
    return vector;
}

static const MemoryRegionOps nmi_ops = {
    .read = nmi_dispatch,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = {.min_access_size = 4, .max_access_size = 4},
};

static void dma_start(Bank *b, unsigned ch)
{
    Kss *s = b->board;
    uint8_t *d = b->regs + ch * DMAC_STRIDE;
    uint32_t ctrl = ldl_le_p(d + 4);

    d[3] &= ~0x20;
    if (!dma_ready(b, d) || (ctrl & (DMAC_DONE | DMAC_ERROR)) ||
        ((ctrl & DMAC_STATUS) && (ctrl & DMAC_STATUS) != (5u << 16))) {
        return;
    }
    stl_le_p(d + 24, ldl_le_p(d + 8));
    stl_le_p(d + 28, ldl_le_p(d + 12));
    if (s->dmac_configured) {
        /* Only the first beat is checked here. Never issue an unchecked
         * protected burst. Stop if both endpoints are permitted. */
        for (unsigned i = 0; i < 2; i++) {
            uint32_t addr = ldl_le_p(d + 8 + 4 * i);
            bool privileged = ctrl & (i ? 0x200 : 0x2000);
            if (dma_denied(s, addr, i, privileged)) {
                dma_result(b, ch, i ? 4 : 3);
                dma_fault(s, addr, i, privileged);
                return;
            }
        }
        finish(s, "dma-policy-unmodeled");
        return;
    }
    if (dma_transfer(s, d)) {
        dma_result(b, ch, 5);
        s->dma++;
    } else {
        s->errors++;
        finish(s, "unsupported-dma");
    }
}

static void dma_write(Bank *b, unsigned off, uint32_t v, unsigned size)
{
    uint8_t *r = b->regs;
    if ((off & ~3u) == DMAC_GLOBAL) {
        reg_store(r + off, size, v);
        uint32_t ctrl = ldl_le_p(r + DMAC_GLOBAL) & 0xbf000000;
        if ((ctrl & 0x84000000) != 0x80000000) {
            ctrl |= 1u << 30;
        }
        stl_le_p(r + DMAC_GLOBAL, ctrl | 1);
        return;
    }
    if (off >= DMAC_CHANNELS * DMAC_STRIDE) {
        if (off >= 0x2020 && off < 0x2840) {
            reg_store(r + off, size, v);
        }
        return;
    }
    unsigned ch = off / DMAC_STRIDE;
    unsigned word = (off % DMAC_STRIDE) & ~3u;
    uint8_t *d = r + ch * DMAC_STRIDE;
    uint32_t ctrl = ldl_le_p(d + 4);
    uint32_t payload = v << ((off & 3) * 8);

    if (word == 0x10) {
        /* Cn clears the pending IRQ and stop code. Bn is not W1C. */
        if (payload & 1) {
            ctrl &= ~(DMAC_DONE | DMAC_STATUS);
            stl_le_p(r + 0x1004, ldl_le_p(r + 0x1004) & ~(1u << ch));
        }
        if (payload & 0x100) {
            ctrl &= ~(DMAC_ERROR | DMAC_STATUS);
            stl_le_p(r + 0x100c, ldl_le_p(r + 0x100c) & ~(1u << ch));
        }
        stl_le_p(d + 4, ctrl);
        return;
    }
    if (word >= 0x18 || ((word == 8 || word == 12) && (d[3] & 0x80))) {
        return;
    }
    reg_store(r + off, size, v);
    if (word == 4) {
        uint32_t next = (ldl_le_p(d + 4) & 0x1c18ff7f) | 0x1100;
        stl_le_p(d + 4, next | (ctrl & (DMAC_DONE | DMAC_ERROR | DMAC_STATUS)));
    } else if (word == 0 && (payload & (1u << 29))) {
        dma_start(b, ch);
    }
}

static void watchdog_expired(void *opaque)
{
    Watchdog *w = opaque;
    finish(w->bank->board, w->bank->map->base == HWDT ? "hwdt" : "swdt");
}

/* 002-07884 chs. 14 and 15. Use virtual nanoseconds and round only the
 * expiration date, not the period of the optional 32768 Hz sub clock. */
static uint64_t watchdog_count(const Watchdog *w)
{
    if (!w->active) {
        return 0;
    }
    uint64_t dt = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) - w->start;
    return dt * w->hz / NANOSECONDS_PER_SECOND;
}

static void watchdog_start(Watchdog *w)
{
    static const unsigned clocks[] = {4000000, 100000, 32768, 8000000};
    uint8_t *r = w->bank->regs;
    uint32_t source = (ldl_le_p(r + 0x48) >> 8) & (w->bank->map->base == HWDT ? 1 : 3);
    uint64_t ticks = (uint64_t)ldl_le_p(r + 0x38) + 1;
    w->hz = clocks[source];
    w->start = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);
    w->active = true;
    w->first = false;
    memcpy(r + 0x4c, r + 0x34, 16);
    timer_mod(w->timer, w->start + DIV_ROUND_UP(ticks * NANOSECONDS_PER_SECOND, w->hz));
}

static void watchdog_write(Watchdog *w, uint32_t off, uint32_t v)
{
    uint8_t *r = w->bank->regs;
    if (off == 0x48 && (v & (1u << 24)) && !w->active) {
        watchdog_start(w);
    } else if (off == 0x10) {
        w->first = ldl_le_p(r + 0x2c) == v;
    } else if (off == 0x18 && w->active) {
        uint64_t elapsed = watchdog_count(w);
        if (!w->first || ldl_le_p(r + 0x30) != v || elapsed < ldl_le_p(r + 0x4c) ||
            elapsed > ldl_le_p(r + 0x50)) {
            finish(w->bank->board, "watchdog-window");
        } else {
            w->services++;
            watchdog_start(w);
        }
    }
}

/* Emulate a fault-free TCFLASH array with its software-driven single-bit
 * ECC test. Only a physical AXI read can produce a correction event. */
static MemTxResult tcflash_read(void *opaque, hwaddr off, uint64_t *value, unsigned size,
                                MemTxAttrs attrs)
{
    Bank *b = opaque;
    Kss *s = b->board;
    uint8_t *r = b->regs;
    const uint8_t *rom = memory_region_get_ram_ptr(&s->flash);
    unsigned faults = ctpop32(ldl_le_p(r + 0x1c)) + ctpop64(ldq_le_p(r + 0x28));
    if (off + size > memory_region_size(&s->flash)) {
        return MEMTX_DECODE_ERROR;
    }
    *value = reg_load(rom + off, size);
    if (faults == 0) {
        return MEMTX_OK;
    }
    if (r[0x10] & 1) {
        return MEMTX_ERROR;
    }
    unsigned sr = faults == 1 ? 0x50 : 0x80;
    uint32_t lane = (off >> 3) & 3;
    stl_le_p(r + sr + 4, (0x019f0000u + (off & ~31u)) | (1u << lane));
    r[sr + 2] |= 1;
    if (faults > 1) {
        return MEMTX_ERROR;
    }
    s->corrected++;
    return MEMTX_OK;
}

static MemTxResult tcflash_tcm_read(void *opaque, hwaddr off, uint64_t *value, unsigned size,
                                    MemTxAttrs attrs)
{
    Bank *b = opaque;
    Kss *s = b->board;
    uint8_t *r = b->regs;
    const uint8_t *rom = memory_region_get_ram_ptr(&s->flash);
    unsigned faults = ctpop32(ldl_le_p(r + 0x1c)) + ctpop64(ldq_le_p(r + 0x28));
    if (off + size > memory_region_size(&s->flash)) {
        return MEMTX_DECODE_ERROR;
    }
    *value = reg_load(rom + off, size);
    s->atcm_events += faults != 0;
    if (faults == 1) {
        s->cflr = (1u << 24) | ((0x009f0000u + off) & 0x7ffff8) | 1;
    }
    if (faults > 1 || ((s->sactlr & 4) && faults)) {
        s->adfsr = (1u << 22) | ((faults == 1) << 21);
        return MEMTX_ERROR | MEMTX_PARITY_ERROR;
    }
    return MEMTX_OK;
}

static bool flash_accepts(void *opaque, hwaddr off, unsigned n, bool write, MemTxAttrs attrs)
{
    return !write;
}

static const MemoryRegionOps tcflash_ops = {
    .read_with_attrs = tcflash_read,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = {.min_access_size = 1, .max_access_size = 4, .accepts = flash_accepts},
};

static const MemoryRegionOps tcflash_tcm_ops = {
    .read_with_attrs = tcflash_tcm_read,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = {.min_access_size = 1, .max_access_size = 4, .accepts = flash_accepts},
};

static MemTxResult work_read(void *opaque, hwaddr off, uint64_t *value, unsigned size,
                             MemTxAttrs attrs)
{
    Bank *b = opaque;
    uint8_t *r = b->regs;
    unsigned faults = ctpop32(ldl_le_p(r + 0x1c)) + ctpop32(ldl_le_p(r + 0x78));
    *value = UINT32_MAX; /* unprogrammed 112 KiB work area */
    if (!faults) {
        return MEMTX_OK;
    }
    if (faults == 1) {
        r[0x2e] |= 1;
        stl_le_p(r + 0x30, 0x0e000000u + (off & ~3u));
        b->board->work_corrected++;
        return MEMTX_OK;
    }
    r[0x60] |= 1;
    stl_le_p(r + 0x70, 0x0e000000u + (off & ~3u));
    return MEMTX_ERROR;
}

static const MemoryRegionOps work_ops = {
    .read_with_attrs = work_read,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = {.min_access_size = 1, .max_access_size = 4, .accepts = flash_accepts},
};

static MemTxResult dtcm_read(void *opaque, hwaddr off, uint64_t *value, unsigned size,
                             MemTxAttrs attrs)
{
    Bank *b = opaque;
    Kss *s = b->board;
    bool sys = b->map->base == SRAM_IF;
    MemoryRegion *mr = sys ? &s->sram : s->tcm;
    const uint8_t *ram = memory_region_get_ram_ptr(mr);
    unsigned faults = ctpop8(b->regs[0] & 0x7f) + ctpop32(ldl_le_p(b->regs + 4));
    if (off + size > memory_region_size(mr)) {
        return MEMTX_DECODE_ERROR;
    }
    *value = reg_load(ram + off, size);
    if (sys) {
        s->sram_events += faults != 0;
        if (faults == 1) {
            b->regs[0x10] |= 1;
            stl_le_p(b->regs + 0x20, SRAM_BASE + (off & ~7u));
        } else if (faults > 1) {
            return MEMTX_ERROR;
        }
        return MEMTX_OK;
    }
    s->btcm_events += faults != 0;
    if (faults == 1) {
        s->cflr = (2u << 24) | (off & 0x7ffff8) | 1;
    }
    if (faults > 1 || ((s->sactlr & 8) && faults)) {
        s->adfsr = (2u << 22) | ((faults == 1) << 21);
        return MEMTX_ERROR | MEMTX_PARITY_ERROR;
    }
    return MEMTX_OK;
}

static void dtcm_write(void *opaque, hwaddr off, uint64_t value, unsigned size)
{
    Bank *b = opaque;
    MemoryRegion *tcm = b->map->base == SRAM_IF ? &b->board->sram : b->board->tcm;
    uint8_t *ram = memory_region_get_ram_ptr(tcm);
    if (off + size <= memory_region_size(tcm)) {
        reg_store(ram + off, size, value);
        memory_region_set_dirty(tcm, off, size);
    }
}

static const MemoryRegionOps dtcm_ops = {
    .read_with_attrs = dtcm_read,
    .write = dtcm_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = {.min_access_size = 1, .max_access_size = 4},
};

static bool allowed(Bank *b, unsigned off, bool write, bool user)
{
    Kss *s = b->board;
    uint32_t base = b->map->base;
    int id = b->map->ppu;
    bool ok = true;

    if (write && b->config_written &&
        ((base == SRAM_IF && (off & ~3u) == 0x18) ||
         (base == TCFLASH && (off & ~3u) == 0x10))) {
        ok = false;
    }
    if (user) {
        if (id < 0) {
            ok = false;
        } else {
            if (b->map->channels) {
                id += off / 1024;
            }
            unsigned mask = write ? 0x200 : 0x100;
            ok &= (s->ppu[mask + id / 8] >> (id & 7)) & 1;
        }
    }
    if (!ok) {
        s->denied++;
    }
    return ok;
}

static bool reg_accepts(void *opaque, hwaddr off, unsigned n, bool write, MemTxAttrs attrs)
{
    Bank *b = opaque;
    if (off + n > b->map->size) {
        return false;
    }
    if (write && attrs.user && (b->map->base == DMA0 || b->map->base == DMAC_MPU)) {
        b->board->denied++;
        return false;
    }
    return allowed(b, off, write, attrs.user);
}

static bool bit_accepts(void *opaque, hwaddr off, unsigned n, bool write, MemTxAttrs attrs)
{
    Bank *b = opaque;
    return n == 1 && reg_accepts(b, off >> 3, 1, write, attrs);
}

/* Polled 32-bit free-running timers. Use a nominal 80 MHz peripheral
 * clock. Leave the interrupt line disconnected until an IRC is present. */
static void frt_update(Bank *b, unsigned channel)
{
    Kss *s = b->board;
    uint8_t *r = b->regs + 1024 * channel;
    uint32_t control = ldl_le_p(r + 8);
    if (control & FRT_STOP) {
        return;
    }
    int64_t ns = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);
    unsigned div = 1u << MIN(control & 15, 8);
    uint64_t ticks = (2 * ns - s->epoch_half_ns[channel]) / (25 * div);
    if (ticks) {
        uint64_t period = (uint64_t)ldl_le_p(r) + 1;
        uint64_t count = ticks + ldl_le_p(r + 4);
        if (count >= period) {
            s->matches += count / period;
            stl_le_p(r + 8, control | FRT_COMPARE);
        }
        stl_le_p(r + 4, count % period);
        s->epoch_half_ns[channel] += ticks * 25 * div;
    }
}

static uint64_t bank_read(void *opaque, hwaddr off, unsigned size)
{
    Bank *b = opaque;
    Kss *s = b->board;
    uint32_t base = b->map->base;

    if ((base == HWDT || base == SWDT) && (off & ~3u) == 8) {
        stl_le_p(b->regs + 8, watchdog_count(&s->watchdog[base == SWDT]));
    }
    if (base == DMA0 && off < DMAC_CHANNELS * DMAC_STRIDE &&
        (off & 63) >= 4 && (off & 63) + size <= 8) {
        uint8_t *d = b->regs + (off & ~63u);
        uint32_t ctrl = ldl_le_p(d + 4);
        bool ready = dma_ready(b, d);
        ctrl = (ctrl & ~(1u << 25)) | ((uint32_t)ready << 25);
        s->last = base + off;
        return extract32(ctrl, 8 * (off & 3), size * 8);
    }
    if (base == FRT) {
        frt_update(b, off / 1024);
    }
    if (base == CLOCKS && off >= 0x10 && off < 0x30 && !(off & 3)) {
        uint8_t *r = b->regs + off;
        if ((*r & 0xc0) == 0x40 &&
            qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) >= s->gear_end[(off - 16) / 4]) {
            *r = (*r & ~0xc2) | 0x80;
        }
    }
    if (base == MFS) {
        unsigned offset = off % 1024;
        s->mfs_reads++;
        s->mfs_status_reads += offset <= 3 && offset + size > 3;
    }
    if (base != EXCFG) {
        s->last = base + off;
    }

    return reg_load(b->regs + off, size);
}

static void profile_end(void *opaque)
{
    Kss *s = opaque;
    uint8_t *r = s->sysc->regs;
    r[0x288] = (r[0x288] & ~RUN_BUSY) | RUN_DONE;
    for (unsigned i = 0; i < G_N_ELEMENTS(s->gear_end); i++) {
        unsigned mask = 1u << (i < 4 ? i + 8 : i + 12);
        if (!(ldl_le_p(r + 0x84) & mask)) {
            s->clocks->regs[0x10 + 4 * i] &= 1;
        }
    }
    s->profile_count++;
}

static bool gear_register(unsigned off)
{
    return off >= 0x10 && off < 0x30 && !(off & 3);
}

static void bank_write(void *opaque, hwaddr off, uint64_t v, unsigned size)
{
    Bank *b = opaque;
    Kss *s = b->board;
    uint32_t base = b->map->base;
    uint8_t *r = b->regs;
    unsigned word = off & ~3u;

    if (base != EXCFG && (base != SYSC || (word != 0 && word != 0x380))) {
        s->last_write = s->last = base + off;
    }
    if (base == DMA0) {
        dma_write(b, off, v, size);
        return;
    }
    if (base == IRC && off == 0xc40 && size == 4 && s->nmi && v == s->nmi) {
        qemu_set_irq(s->fiq, 0);
        s->nmi = 0;
        s->eoi++;
        return;
    }
    if (base == MFS) {
        /* 002-07884 chs. 34-36. UART/CSIO with no serial peer. The status
         * byte is read-only except for clearing errors. UPCL self-clears
         * and restores the idle flags. Data writes need a shift engine. */
        unsigned ch = off / 1024;
        unsigned offset = off % 1024;
        uint8_t *port = r + ch * 1024;
        ++s->mfs;
        if (offset >= 4 && offset < 8) {
            s->mfs_data_writes++;
            finish(s, "mfs-transfer-unmodeled");
            return;
        }
        reg_store(r + off, size, v);
        if (offset < 4 && (port[0] >> 5) <= 2) {
            if (port[1] & 0x80) {
                port[1] &= ~0x80;
                port[9] &= ~1; /* SACSR.TINT */
            }
            port[3] = MFS_IDLE;
        }
        return;
    }
    if (base == DMAC_MPU) {
        dma_mpu_write(b, off, v, size);
        return;
    }
    if (base == PPU) {
        /* Only a privileged, aligned word write can change the
         * configuration latch. The status field is read-only. */
        if (word == 8) {
            r[4] = size != 4 || off != 8 || v != 0x35ab16cc;
            return;
        }
        if (word == 4 || (r[4] & 1)) {
            return;
        }
    }
    if (base == SYSC && off == 0 && size == 4) {
        s->reset_enabled = v == 0x5cacce55;
        return;
    }
    if (base == PRESCALER && word == 4) {
        return;
    }
    if (base == SYSC && word == 0x288) {
        return;
    }
    if (base == SYSC && word == 0x290) {
        if (s->reset_enabled && off == 0x290) {
            r[0x288] &= ~(v & RUN_DONE);
        }
        s->reset_enabled = false;
        return;
    }
    if (base == SYSC && word == 0x380) {
        if (s->reset_enabled && size == 1) {
            if (off == 0x382 && v == 0xa5) {
                finish(s, "software-hard-reset");
            } else if (off == 0x380 && v == 0x5a) {
                finish(s, "software-reset");
            }
        }
        s->reset_enabled = false;
        return;
    }
    if (base == SYSC && off == 0xfc && s->reset_enabled && v == 0xab &&
        s->sysc1->regs[0xfc] == 0xab && !(r[0x288] & RUN_BUSY)) {
        uint8_t wait = s->clocks->regs[0xc];
        /* Approximate the longest stabilization window on the main clock. */
        int64_t cycles = 1LL << (9 + MAX(wait & 7, (wait >> 4) & 7));
        r[0x288] |= RUN_BUSY;
        s->sysc1->regs[0xfc] = 0;
        timer_mod(s->profile, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + cycles * MAIN_CLK_NS);
    }
    if (base == CLOCKS && gear_register(off)) {
        uint8_t status = r[off] & 0xc2;
        unsigned index = (off - 16) / 4;
        unsigned enable = 1u << (index < 4 ? index + 8 : index + 12);
        if ((v & 3) == 3 && !status && !(s->sysc->regs[0x288] & RUN_BUSY) &&
            (ldl_le_p(s->sysc->regs + 0x84) & enable)) {
            unsigned steps = 64 - (r[off + 1] & 63);
            unsigned width = (r[off + 1] >> 6) + 1;
            int64_t cycles = (r[off + 2] + 1) * DIV_ROUND_UP(steps, width);
            s->gear_end[index] = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + cycles * 8;
            status = 0x42;
            s->gear_count++;
        }
        v = (v & ~0xc2ull) | status;
    }
    if (base == SYSC) {
        s->reset_enabled = false;
    }

    if (base == SRAM_IF || base == BACKUP_IF || base == TCRAM) {
        bool sys = base == SRAM_IF;
        unsigned lock = base == BACKUP_IF ? 5 : 1;
        unsigned control = sys ? 12 : base == TCRAM ? 8 : 0;
        if (off == control && size == 4) {
            if (v == (sys ? 0x5ecc551fu : 0xacc55eccu)) {
                r[lock] &= ~1;
            } else if (v == (sys ? 0x551fb10cu : 0x5eccb10cu)) {
                r[lock] |= 1;
            }
            return;
        }
        if (r[lock] & 1) {
            return;
        }
    }
    if (base == SRAM_IF && word == 0x10) {
        if ((v << (8 * (off & 3))) & 0x100) {
            r[0x10] &= ~1;
        }
        return;
    }
    if ((base == SRAM_IF && word == 0x18) || (base == TCFLASH && word == 0x10)) {
        b->config_written = true;
    }
    if ((base == TCFLASH && (word == 0x50 || word == 0x80)) ||
        (base == 0xb0412000 && word == 0x2c)) {
        /* FSECIR has separate enable, write-to-clear and pending bits. */
        if (off == word) {
            r[word] = v & 1;
        }
        if ((v << (8 * (off & 3))) & 0x100) {
            r[word + 2] &= ~1;
        }
        return;
    }
    if (base == 0xb0412000 && word == 0x64) {
        if (v & 1) {
            r[0x60] &= ~1;
        }
        return;
    }
    if (base == BACKUP_IF && word == 0x30) {
        r[0xf] &= ~(((v << (8 * (off & 3))) >> 24) & 5);
        return;
    }
    if (base == BACKUP_IF && off == 0xf) {
        v &= 0xa | (r[0xf] & 5);
    }
    if (base == FRT) {
        unsigned ch = off / 1024;
        uint8_t *sync = r + ch * 1024;
        frt_update(b, ch);
        uint32_t previous = ldl_le_p(sync + 8);
        if ((word % 1024) == 0x10) {
            stl_le_p(sync + 8, previous & ~(v << (8 * (off & 3)) & FRT_COMPARE));
            return;
        }
        reg_store(r + off, size, v);
        if ((word % 1024) == 8) {
            uint32_t ctrl = ldl_le_p(sync + 8);
            if ((ctrl ^ previous) & FRT_STOP) {
                s->epoch_half_ns[ch] = 2 * qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);
            }
            stl_le_p(sync + 8, (ctrl & ~FRT_COMPARE) | (previous & FRT_COMPARE));
        }
        return;
    }
    reg_store(r + off, size, v);
    switch (base) {
    case PRESCALER:
        /* Only the local clock divider. No bus, frames or external I/O. */
        if (word == 0) {
            r[4] = (r[1] & 1) ? 4 : 2;
        }
        break;
    case BACKUP_IF:
        if (word == 0x10 && (r[0x12] & 1)) {
            unsigned index = lduw_le_p(r + 0xc);
            unsigned num = ctpop8(r[0x10]) * ctpop8(r[0x11]);
            if (index < (32 * KiB) / 4 && num) {
                s->backup_events++;
                r[0xf] |= num == 1 ? 1 : 4;
            }
            r[0x12] &= ~1;
        }
        break;
    case EXCFG:
        if (word == 0x360 && (r[0x361] & 1)) {
            uint8_t tmp[16];
            memcpy(tmp, r + 0x3c4, sizeof(tmp));
            memcpy(r + 0x3c4, r + 0x384, sizeof(tmp));
            memcpy(r + 0x384, tmp, sizeof(tmp));
            r[0x361] &= ~1;
            s->swaps++;
        }
        break;

    case SWDT:
    case HWDT:
        watchdog_write(&s->watchdog[base == SWDT], off, v);
        break;
    case 0xb0641000:
        s->lcd++;
        break;
    case SRAM_IF:
        if (word < 8) {
            memory_region_set_enabled(&s->sram_test, (r[0] & 0x7f) || ldl_le_p(r + 4));
        }
        break;
    case TCRAM:
        if (word < 8) {
            memory_region_set_enabled(&s->dtcm_test, (r[0] & 0x7f) || ldl_le_p(r + 4));
        }
        break;
    case TCFLASH:
        if (word == 0x1c || word == 0x28 || word == 0x2c) {
            memory_region_set_enabled(&s->check, ldl_le_p(r + 0x1c) || ldq_le_p(r + 0x28));
            memory_region_set_enabled(&s->check_tcm,
                                      ldl_le_p(r + 0x1c) || ldq_le_p(r + 0x28));
            s->flash_events++;
        }
        break;
    }
}

static uint64_t bit_read(void *opaque, hwaddr off, unsigned size)
{
    return (bank_read(opaque, off >> 3, 1) >> (off & 7)) & 1;
}

static void bit_write(void *opaque, hwaddr off, uint64_t v, unsigned size)
{
    Bank *b = opaque;
    unsigned bit = 1u << (off & 7);
    bank_write(b, off >> 3, (b->regs[off >> 3] & ~bit) | ((v & 1) ? bit : 0), 1);
}

static const MemoryRegionOps reg_ops = {
    .read = bank_read,
    .write = bank_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = {.min_access_size = 1, .max_access_size = 4, .accepts = reg_accepts},
};
static const MemoryRegionOps bit_ops = {
    .read = bit_read,
    .write = bit_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = {.min_access_size = 1, .max_access_size = 1, .accepts = bit_accepts},
};

static uint32_t bit_alias(uint32_t base)
{
    switch (base >> 20) {
    case 0xb03:
        return 0xb1000000 + (base - 0xb0300000) * 8;
    case 0xb04:
        return 0xb1100000 + (base - 0xb0400000) * 8;
    case 0xb06:
        return 0xb0800000 + (base - 0xb0600000) * 8;
    case 0xb47:
    case 0xb48:
        return 0xb7000000 + (base - 0xb4700000) * 8;
    default:
        return 0;
    }
}

static void map_bank(MachineState *m, Kss *s, unsigned index)
{
    const Mapping *map = &layout[index];
    Bank *b = &s->banks[index];
    uint32_t alias = bit_alias(map->base);
    b->board = s;
    b->map = map;
    b->regs = g_malloc0(map->size);
    memory_region_init_io(&b->mmio, OBJECT(m), &reg_ops, b, "kss-io", map->size);
    memory_region_add_subregion(get_system_memory(), map->base, &b->mmio);
    if (alias) {
        memory_region_init_io(&b->bits, OBJECT(m), &bit_ops, b, "kss-bit", map->size * 8);
        memory_region_add_subregion(get_system_memory(), alias, &b->bits);
    }
    if (map->base == SRAM_IF) {
        memory_region_init_io(&s->sram_test, OBJECT(m), &dtcm_ops, b, "kss-sys-sram",
                              memory_region_size(&s->sram));
        memory_region_set_enabled(&s->sram_test, false);
        memory_region_add_subregion_overlap(get_system_memory(), SRAM_BASE, &s->sram_test, 1);
    }
    if (map->base == TCRAM) {
        memory_region_init_io(&s->dtcm_test, OBJECT(m), &dtcm_ops, b, "kss-tcm-sram",
                              memory_region_size(s->tcm));
        memory_region_set_enabled(&s->dtcm_test, false);
        memory_region_add_subregion_overlap(get_system_memory(), 0, &s->dtcm_test, 1);
    }
    if (map->base == TCFLASH) {
        memory_region_init_io(&s->check, OBJECT(m), &tcflash_ops, b, "kss-tcflash-read",
                              memory_region_size(&s->flash));
        memory_region_set_enabled(&s->check, false);
        memory_region_add_subregion_overlap(get_system_memory(), 0x019f0000, &s->check, 1);
        memory_region_init_io(&s->check_tcm, OBJECT(m), &tcflash_tcm_ops, b, "kss-tcm-read",
                              memory_region_size(&s->flash));
        memory_region_set_enabled(&s->check_tcm, false);
        memory_region_add_subregion_overlap(get_system_memory(), 0x009f0000, &s->check_tcm,
                                            1);
    }
    if (map->base == 0xb0412000) {
        s->work_bank = b;
    }
    if (map->base == PPU) {
        s->ppu = b->regs;
    } else if (map->base == HWDT || map->base == SWDT) {
        Watchdog *w = &s->watchdog[map->base == SWDT];
        w->bank = b;
        w->timer = timer_new_ns(QEMU_CLOCK_VIRTUAL, watchdog_expired, w);
    }
}

static void kss_reset(void *opaque)
{
    Kss *s = opaque;
    CPUARMState *env = &ARM_CPU(s->cpu)->env;
    memory_region_set_enabled(&s->check, false);
    memory_region_set_enabled(&s->check_tcm, false);
    memory_region_set_enabled(&s->dtcm_test, false);
    memory_region_set_enabled(&s->sram_test, false);
    s->sactlr = s->adfsr = s->cflr = 0;
    s->corrected = s->work_corrected = s->prefetch = 0;
    s->first_ifar = s->first_ifsr = s->undefined = 0;
    s->dmac_faults = s->data_faults = s->last_dfar = s->unmapped = 0;
    s->unmapped_write = false;
    s->stopped = s->reset_enabled = s->dmac_configured = false;
    s->dma = s->errors = s->svc = s->denied = 0;
    s->atcm_events = s->btcm_events = s->sram_events = s->backup_events = 0;
    s->mfs_reads = s->mfs_status_reads = s->mfs_data_writes = 0;
    s->last = s->last_write = s->lcd = s->mfs = s->swaps = s->flash_events = 0;
    s->profile_count = s->gear_count = 0;
    memset(s->gear_end, 0, sizeof(s->gear_end));
    memset(s->epoch_half_ns, 0, sizeof(s->epoch_half_ns));
    timer_del(s->profile);
    for (unsigned i = 0; i < G_N_ELEMENTS(layout); i++) {
        Bank *b = &s->banks[i];
        uint8_t *r = b->regs;
        b->config_written = false;
        memset(r, 0, b->map->size);
        switch (b->map->base) {
        case PPU:
            for (unsigned p = 0x80; p <= 0x200; p += 0x80) {
                memset(r + p, 0xff, 48);
            }
            r[4] = 1;
            break;
        case 0xb0600400:
            stl_le_p(r + 8, 0x0006001e);
            break;
        case 0xb0600500:
            stl_le_p(r + 8, 0x00060200);
            break;
        case DMA0:
            for (unsigned ch = 0; ch < DMAC_CHANNELS; ch++) {
                stl_le_p(r + ch * DMAC_STRIDE, 0x000f0000);
                stl_le_p(r + ch * DMAC_STRIDE + 4, 0x337f);
                stl_le_p(r + 0x2800 + ch * 4, ch);
            }
            stl_le_p(r + DMAC_GLOBAL, 0x40000001);
            stl_le_p(r + 0x1014, 0x00010500);
            break;
        case DMAC_MPU:
            s->mpu = r;
            s->nmi_written = false;
            r[1] = r[4] = 1;
            stl_le_p(r + 0x74, 0x000d0000);
            for (unsigned j = 0; j < 16; ++j) {
                r[dma_region(j) + 8] = 0x7f;
            }
            break;
        case IRC:
            s->irc = r;
            s->nmi = s->nmi_count = s->eoi = 0;
            qemu_set_irq(s->fiq, 0);
            break;
        case SYSC1:
            s->sysc1 = b;
            break;
        case CLOCKS:
            s->clocks = b;
            r[0xc] = 0xff;
            stl_le_p(r + 0x80, 0x006000ee);
            /* Handoff after a prior PLL0 gear-up. */
            r[0x10] = s->handoff ? 0x81 : 1;
            break;
        case SYSC:
            s->sysc = b;
            r[0x288] = RUN_MODE | RUN_DONE;
            stl_le_p(r + 0x84, s->handoff ? 0x107 : 7);
            stl_le_p(r + 0x94, s->handoff ? 0x00780102 : 0x000d0100);
            r[0x390] = r[0x3a0] = 1; /* power on */
            break;
        case SRAM_IF:
            stl_le_p(r, 0x03030100);
            r[0x18] = 1; /* SRCFG_ECCE reset value, independent of INTE */
            break;
        case MFS:
            for (unsigned j = 0; j < b->map->size; j += 1024) {
                r[j + 3] = MFS_IDLE;
            }
            break;
        case FRT:
            s->matches = 0;
            for (unsigned j = 0; j < G_N_ELEMENTS(s->epoch_half_ns); j++) {
                r[1024 * j + 8] = FRT_STOP;
                stl_le_p(r + 1024 * j, UINT32_MAX);
            }
            break;
        case PRESCALER:
            r[1] = 1;
            r[4] = 4;
            break;
        case TCRAM:
            r[1] = 1;
            break;
        case BACKUP_IF:
            r[5] = 1;
            break;
        case SWDT:
            r[0x48] = 3;
            stl_le_p(r + 0x38, 0x01000000);
            stl_le_p(r + 0x40, 0x80000000);
            break;
        case HWDT:
            /* Modeled handoff with the 0088 application's RUN/PSS windows. */
            stl_le_p(r + 0x20, 3u << 16);
            r[0x2c] = 0x55;
            r[0x30] = 0xaa;
            stl_le_p(r + 0x38, 2000000);
            stl_le_p(r + 0x40, 2000000);
            stl_le_p(r + 0x48, 0x011f0005);
            break;
        }
    }
    for (unsigned i = 0; i < 2; i++) {
        s->watchdog[i].active = s->watchdog[i].first = false;
        s->watchdog[i].services = 0;
        timer_del(s->watchdog[i].timer);
    }
    watchdog_start(&s->watchdog[0]);
    int64_t window = s->handoff ? 12000000000LL : 40000000;
    timer_mod(s->limit, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + window);
    cpu_reset(s->cpu);
    if (s->use_regions) {
        /* Model the handoff once, before the first instruction. The guest
         * controls subsequent MPU programming and activation. */
        for (unsigned i = 0; i < 16; ++i) {
            env->pmsav7.drbar[i] = ldl_le_p(s->regions + 12 * i) & 0xffffffe0;
            env->pmsav7.drsr[i] = ldl_le_p(s->regions + 12 * i + 4) & 0xff3f;
            env->pmsav7.dracr[i] = ldl_le_p(s->regions + 12 * i + 8) & 0x173f;
        }
    }
    cpu_set_pc(s->cpu, s->entry);
    env->cp15.cpacr_el1 |= 0xfu << 20;
    env->cp15.sctlr_el[1] |= SCTLR_VE | SCTLR_NMFI;
    env->vfp.xregs[ARM_VFP_FPEXC] |= 1u << 30;
    arm_rebuild_hflags(env);
}

/* Arm DDI 0460C table 4-26. ECC correction is on at reset. */
static uint64_t sactlr_read(CPUARMState *env, const ARMCPRegInfo *ri)
{
    Kss *s = env_cpu(env)->opaque;
    return s->sactlr;
}

static void sactlr_write(CPUARMState *env, const ARMCPRegInfo *ri, uint64_t value)
{
    Kss *s = env_cpu(env)->opaque;
    s->sactlr = value & 0x7f3f0f;
}

static uint64_t adfsr_read(CPUARMState *env, const ARMCPRegInfo *ri)
{
    Kss *s = env_cpu(env)->opaque;

    return s->adfsr;
}

static void adfsr_write(CPUARMState *env, const ARMCPRegInfo *ri, uint64_t value)
{
    Kss *s = env_cpu(env)->opaque;
    s->adfsr = value & 0x0ff03fe0u;
}

static uint64_t cflr_read(CPUARMState *env, const ARMCPRegInfo *ri)
{
    Kss *s = env_cpu(env)->opaque;
    return s->cflr;
}

static void cflr_write(CPUARMState *env, const ARMCPRegInfo *ri, uint64_t value)
{
    Kss *s = env_cpu(env)->opaque;
    s->cflr = value & 0x037ffffbu;
}

static const ARMCPRegInfo kss_cp15[] = {
    {.name = "KSS-CFLR",
     .cp = 15,
     .opc1 = 0,
     .crn = 15,
     .crm = 3,
     .opc2 = 0,
     .access = PL1_RW,
     .type = ARM_CP_NO_RAW,
     .readfn = cflr_read,
     .writefn = cflr_write},
    {.name = "KSS-ADFSR",
     .cp = 15,
     .opc1 = 0,
     .crn = 5,
     .crm = 1,
     .opc2 = 0,
     .access = PL1_RW,
     .type = ARM_CP_NO_RAW | ARM_CP_OVERRIDE,
     .readfn = adfsr_read,
     .writefn = adfsr_write},
    {.name = "SACTLR",
     .cp = 15,
     .opc1 = 0,
     .crn = 15,
     .crm = 0,
     .opc2 = 0,
     .access = PL1_RW,
     .type = ARM_CP_NO_RAW,
     .readfn = sactlr_read,
     .writefn = sactlr_write},
};

static void load_kss(Kss *s, MachineState *m)
{
    /* Bound the read independently of the size and fingerprint checks in
     * the launcher. Each block contains a load address and entry vector. */
    g_autofree uint8_t *image = g_malloc(APP_BYTES + 1);
    ssize_t size = load_image_size(m->kernel_filename, image, APP_BYTES + 1);
    if (size != APP_BYTES && size != 162464) {
        error_report("Invalid J285 0088 ARM image size");
        exit(1);
    }
    uint32_t base = ldl_le_p(image + 8);
    bool app = base == APP_BASE - 32 && size == APP_BYTES;
    bool aux = (base == 0x01da0000 || base == 0x01d60000) && size == 162464;
    if ((!app && !aux) || ldl_le_p(image + 4) + 16 != size ||
        ldl_le_p(image + 32) != 0xe51ff004 || ldl_le_p(image + 36) != ldl_le_p(image) ||
        ldl_le_p(image) != base + (app ? 0x48 : 0x244)) {
        error_report("Unexpected J285 0088 header or vector");
        exit(1);
    }
    if (m->kernel_cmdline && *m->kernel_cmdline) {
        if (strcmp(m->kernel_cmdline, "handoff") != 0) {
            error_report("kss-lab: only the 'handoff' profile is supported");
            exit(1);
        }
        s->handoff = true;
    }
    s->entry = base + 64;
    s->use_regions = app && s->handoff;
    if (s->use_regions) {
        /* Candidate 16-entry table referenced by the application itself.
         * The missing boot ROM's actual initial state is unknown. */
        memcpy(s->regions, image + (0x01c035dc - APP_BASE), sizeof(s->regions));
    }
    rom_add_blob_fixed("kss-code", image, size, base + 32);
}

static void kss_init(MachineState *m)
{
    MemoryRegion *sys = get_system_memory();
    Kss *s = g_new0(Kss, 1);
    if (!m->kernel_filename || m->ram_size != 128 * KiB) {
        error_report("kss-lab requires an SW0088 application and 128 KiB TCM");
        exit(1);
    }
    s->cpu = CPU(object_new(m->cpu_type));
    s->cpu->opaque = s;
    set_feature(&ARM_CPU(s->cpu)->env, ARM_FEATURE_KSS_R5);
    qdev_realize(DEVICE(s->cpu), NULL, &error_fatal);
    s->fiq = qdev_get_gpio_in(DEVICE(s->cpu), ARM_CPU_FIQ);
    define_arm_cp_regs(ARM_CPU(s->cpu), kss_cp15);
    arm_register_pre_el_change_hook(ARM_CPU(s->cpu), exception_entry, s);
    s->tcm = m->ram;
    memory_region_add_subregion(sys, 0, s->tcm);
    memory_region_init_alias(&s->alias, OBJECT(m), "kss-tcm-axi", s->tcm, 0, 128 * KiB);
    memory_region_add_subregion(sys, DTCM_BASE, &s->alias);
    memory_region_init_ram(&s->sram, NULL, "kss-sram", 384 * KiB, &error_fatal);
    memory_region_add_subregion(sys, SRAM_BASE, &s->sram);
    memory_region_init_ram(&s->backup, NULL, "kss-backup", 32 * KiB, &error_fatal);
    memory_region_add_subregion(sys, BACKUP_BASE, &s->backup);
    memory_region_init_rom(&s->flash, NULL, "kss-flash", 0x410000, &error_fatal);
    memset(memory_region_get_ram_ptr(&s->flash), 0xff, 0x410000);
    memory_region_add_subregion(sys, 0x019f0000, &s->flash);
    memory_region_init_alias(&s->flash_tcm, OBJECT(m), "kss-flash-tcm", &s->flash, 0,
                             0x410000);
    memory_region_add_subregion(sys, 0x009f0000, &s->flash_tcm);
    load_kss(s, m);

    /* The three work flash windows share one erased, volatile model. */
    for (unsigned i = 0; i < G_N_ELEMENTS(layout); i++) {
        map_bank(m, s, i);
    }
    memory_region_init_io(&s->work, OBJECT(m), &work_ops, s->work_bank, "kss-work",
                          112 * KiB);
    memory_region_add_subregion(sys, 0x0e000000, &s->work);
    for (unsigned i = 0; i < 2; i++) {
        memory_region_init_alias(&s->mirror[i], OBJECT(m), "kss-work-mirror", &s->work, 0,
                                 112 * KiB);
        memory_region_add_subregion(sys, 0x0e200000 + i * MiB, &s->mirror[i]);
    }

    /* Separate ROM vector stub: LDR pc, [pc, #-0x48] dispatches only to
     * the four active exception vectors programmed by the application. */
    memory_region_init_rom(&s->vectors, NULL, "kss-vectors", 32, &error_fatal);
    uint8_t *rom = memory_region_get_ram_ptr(&s->vectors);
    for (unsigned i = 1; i <= 4; i++) {
        stl_le_p(rom + 4 * i, 0xe51ff048);
    }
    stl_le_p(rom + 28, 0xe51ff004); /* FIQ: LDR pc, [pc, #-4] */
    memory_region_add_subregion(sys, 0xffff0000, &s->vectors);
    memory_region_init_io(&s->nmi_vector, OBJECT(m), &nmi_ops, s, "kss-nmi", 4);
    memory_region_add_subregion(sys, 0xffff0020, &s->nmi_vector);

    s->profile = timer_new_ns(QEMU_CLOCK_VIRTUAL, profile_end, s);
    s->limit = timer_new_ns(QEMU_CLOCK_VIRTUAL, time_limit, s);
    qemu_register_reset(kss_reset, s);
}

static void kss_class(MachineClass *mc)
{
    static const char *const cpus[] = {ARM_CPU_TYPE_NAME("cortex-r5f"), NULL};
    mc->desc = "J285 KSS isolated ARM application probe";
    mc->max_cpus = 1;
    mc->valid_cpu_types = cpus;
    mc->default_cpu_type = cpus[0];
    mc->default_ram_id = "kss-tcm";
    mc->default_ram_size = 128 * KiB;
    mc->init = kss_init;
}

DEFINE_MACHINE_ARM("kss-lab", kss_class)
