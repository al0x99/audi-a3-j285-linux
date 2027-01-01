/* SPDX-License-Identifier: GPL-2.0-or-later */
/*
 * Trace completed 32-bit pipe A accesses in the experimental TCG build.
 * The BQL serializes the buffer and the exit notifier. Keep file I/O out
 * of the measured path and make a missing footer or overflow detectable.
 */
#include "system/system.h"

typedef struct {
    uint32_t cpu, reg, value;
    bool owned;
    int64_t before, acquired, done;
    int64_t cpu_before, cpu_acquired, cpu_done;
    int64_t virtual_acquired, virtual_done;
} LabMmioEvent;

static LabMmioEvent lab_mmio_buffer[131072];
static unsigned lab_mmio_used;
static uint64_t lab_mmio_dropped;

static int64_t lab_mmio_clock(clockid_t id)
{
    struct timespec ts;

    if (clock_gettime(id, &ts)) {
        return -1;
    }
    return (int64_t)ts.tv_sec * 1000000000 + ts.tv_nsec;
}

static void lab_mmio_flush(Notifier *n, void *data)
{
    fprintf(stderr, "APL bql1_fields seq cpu reg value owned before_ns "
            "acquired_ns done_ns cpu_before_ns cpu_acquired_ns cpu_done_ns "
            "virtual_acquired_ns virtual_done_ns\n");
    for (unsigned i = 0; i < lab_mmio_used; i++) {
        const LabMmioEvent *e = &lab_mmio_buffer[i];

        fprintf(stderr, "APL bql1 %u %u %u %u %d %" PRId64 " %" PRId64
                " %" PRId64 " %" PRId64 " %" PRId64 " %" PRId64
                " %" PRId64 " %" PRId64 "\n",
                i + 1, e->cpu, e->reg, e->value, e->owned, e->before,
                e->acquired, e->done, e->cpu_before, e->cpu_acquired,
                e->cpu_done, e->virtual_acquired, e->virtual_done);
    }
    fprintf(stderr, "APL bql1_end rows=%u dropped=%" PRIu64 "\n",
            lab_mmio_used, lab_mmio_dropped);
}

static void lab_mmio_before(LabMmioEvent *e)
{
    e->owned = bql_locked();
    e->cpu_before = lab_mmio_clock(CLOCK_THREAD_CPUTIME_ID);
    e->before = lab_mmio_clock(CLOCK_MONOTONIC);
}

static void lab_mmio_acquired(LabMmioEvent *e)
{
    e->acquired = lab_mmio_clock(CLOCK_MONOTONIC);
    e->cpu_acquired = lab_mmio_clock(CLOCK_THREAD_CPUTIME_ID);
    e->virtual_acquired = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);
}

static void lab_mmio_done(LabMmioEvent *e, CPUState *cpu, MemoryRegion *mr,
                          hwaddr offset, uint32_t value)
{
    static Notifier on_exit = { .notify = lab_mmio_flush };

    e->done = lab_mmio_clock(CLOCK_MONOTONIC);
    e->cpu_done = lab_mmio_clock(CLOCK_THREAD_CPUTIME_ID);
    e->virtual_done = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);
    if (g_strcmp0(memory_region_name(mr), "graphics-bar0") != 0) {
        return;
    }
    if (lab_mmio_used == ARRAY_SIZE(lab_mmio_buffer)) {
        lab_mmio_dropped++;
        return;
    }
    if (!lab_mmio_used) {
        qemu_add_exit_notifier(&on_exit);
    }
    e->cpu = cpu->cpu_index;
    e->reg = offset;
    e->value = value;
    lab_mmio_buffer[lab_mmio_used++] = *e;
}
