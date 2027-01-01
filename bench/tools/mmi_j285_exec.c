/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Passive TCG observer. Compare translated instructions with the local image.
 * The graphics probe checks public GL bindings and one status enum. It neither
 * dereferences guest pointers nor writes guest state. */
#include <qemu-plugin.h>
#include <inttypes.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

QEMU_PLUGIN_EXPORT int qemu_plugin_version = QEMU_PLUGIN_VERSION;
enum { COUNT = 8, BYTES = 24, BASE = 0x10000, LIMIT = 4 * 1024 * 1024 };
enum { REGIONS = 4, GTF2 = 2, MAX_LABELS = 16, MAX_APIS = 64 };

static struct {
    uint32_t size;
    unsigned char *code;
    atomic_uchar *visited;
} programs[COUNT];
static FILE *record;
static atomic_bool started;
static atomic_uint loaders;

/* Optional stage 1 measurements use the physical address to disambiguate
 * overlapping virtual mappings. A region can include libraries and tasks. */
struct counter {
    uint64_t total, pending, last_ms;
};
static struct region {
    uint32_t base, size;
    unsigned char *code;
    struct qemu_plugin_scoreboard *counts;
} regions[REGIONS];
static struct label {
    uint32_t base, size;
    atomic_uint_fast64_t coverage;
} labels[MAX_LABELS];
static uint32_t label_count;
static bool candidate[4096];
static bool api_site[4096];
struct api_counter {
    atomic_uint_fast64_t calls, first, last;
    atomic_bool ambiguous;
};
static struct graphics_api {
    uint32_t site;
    atomic_uint target;
    atomic_bool incomplete;
    struct api_counter direct;
} api[MAX_APIS];
static uint32_t egl_count, gl_count, check_site;
static uint32_t dispatch_start, dispatch_size;
static struct api_counter *dispatch;
static struct qemu_plugin_register *rax[8];
static atomic_uint checks, complete, unreadable;
static atomic_uint_fast64_t first_check;

static uint64_t milliseconds(void)
{
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (uint64_t)t.tv_sec * 1000 + t.tv_nsec / 1000000;
}

static void init_graphics(unsigned cpu, void *data)
{
    if (cpu >= 8)
        return;
    GArray *regs = qemu_plugin_get_registers();
    for (unsigned i = 0; i < regs->len; i++) {
        qemu_plugin_reg_descriptor *r = &g_array_index(regs, qemu_plugin_reg_descriptor, i);
        if (!strcmp(r->name, "rax"))
            rax[cpu] = r->handle;
    }
    g_array_free(regs, true);
}

/* The driver can call glFlush before the renderer looks it up. Count
 * aligned entries in this load from the start. Only report addresses
 * independently confirmed by the renderer's named lookups in this run. */
static struct api_counter *dispatch_slot(uint64_t pc)
{
    uint64_t off = pc - dispatch_start;
    return off < dispatch_size && !(off % 16) ? &dispatch[off / 16] : NULL;
}

static void bind_graphics(struct graphics_api *a, uint32_t target)
{
    struct api_counter *slot = dispatch_slot(target);
    uint32_t old = 0;
    if (!slot) {
        a->incomplete = true;
    } else if (!atomic_compare_exchange_strong(&a->target, &old, target) && old != target) {
        /* Never reassign earlier counts to a new name, even if a later
         * lookup goes back to the original address. */
        a->incomplete = true;
        slot->ambiguous = true;
    }
}

static void graphics_result(unsigned cpu, void *data)
{
    struct graphics_api *a = data;
    GByteArray *buf = g_byte_array_new();
    uint64_t value = 0;
    bool ok = cpu < 8 && rax[cpu] && qemu_plugin_read_register(rax[cpu], buf) &&
              buf->len == sizeof(value);
    if (ok)
        memcpy(&value, buf->data, sizeof(value));
    g_byte_array_free(buf, true);
    value = GUINT64_FROM_LE(value);
    if (!a) {
        /* Observe the ESEL comparison independently of the GL binding. */
        if (!atomic_fetch_add(&checks, 1))
            first_check = milliseconds();
        if (!ok)
            atomic_fetch_add(&unreadable, 1);
        else if ((uint32_t)value == 0x8cd5)
            atomic_fetch_add(&complete, 1);
        return;
    }
    if (!ok || value < BASE || value - BASE >= regions[GTF2].size) {
        a->incomplete = true;
        return;
    }
    bind_graphics(a, (uint32_t)value);
}

static void entered_api(unsigned cpu, void *data)
{
    struct api_counter *c = data;
    uint_fast64_t now = milliseconds();
    atomic_fetch_add_explicit(&c->calls, 1, memory_order_relaxed);
    uint_fast64_t first = c->first, last = c->last;
    while ((!first || now < first) && !atomic_compare_exchange_weak(&c->first, &first, now)) {}
    while (now > last && !atomic_compare_exchange_weak(&c->last, &last, now)) {}
}

/* An entry may also be reached by fall-through inside a translated block.
 * Check the instruction itself, even beyond the matched 24-byte prefix. */
static void observe_graphics(struct qemu_plugin_insn *ins, uint64_t block_pc)
{
    uint64_t pc = qemu_plugin_insn_vaddr(ins);
    struct api_counter *slot = dispatch_slot(pc);
    bool site = api_site[pc & 4095];
    if (!slot && !site)
        return;
    struct region *r = &regions[GTF2];
    uint64_t off = pc - BASE, physical;
    unsigned char bytes[16];
    size_t n = qemu_plugin_insn_size(ins);
    if (!n || n > sizeof(bytes) || off >= r->size || n > r->size - off)
        return;
    if ((pc >> 12) != (block_pc >> 12) &&
        (!qemu_plugin_translate_vaddr(pc, &physical) || physical != r->base + off))
        return;
    if ((pc & 4095) + n > 4096 &&
        (!qemu_plugin_translate_vaddr(pc + n - 1, &physical) || physical != r->base + off + n - 1))
        return;
    if (qemu_plugin_insn_data(ins, bytes, n) != n || memcmp(bytes, r->code + off, n))
        return;
    if (slot)
        qemu_plugin_register_vcpu_insn_exec_cb(ins, entered_api, QEMU_PLUGIN_CB_NO_REGS, slot);
    if (!site)
        return;
    if (pc == check_site && n == 5 && !memcmp(bytes, "\x3d\xd5\x8c\0\0", 5))
        qemu_plugin_register_vcpu_insn_exec_cb(ins, graphics_result, QEMU_PLUGIN_CB_R_REGS, NULL);
    for (unsigned i = 0; i < egl_count + gl_count; i++) {
        if (pc != api[i].site)
            continue;
        if (i >= egl_count)
            qemu_plugin_register_vcpu_insn_exec_cb(ins, graphics_result, QEMU_PLUGIN_CB_R_REGS, &api[i]);
        else if (!slot)
            qemu_plugin_register_vcpu_insn_exec_cb(ins, entered_api, QEMU_PLUGIN_CB_NO_REGS, &api[i].direct);
    }
}

/* Observe the addresses of loads only. A complete label can be read one
 * byte at a time by a short string routine, across several translated blocks. */
static void label_read(unsigned cpu, qemu_plugin_meminfo_t info, uint64_t va, void *data)
{
    if (!candidate[va & 4095])
        return;
    struct qemu_plugin_hwaddr *where = qemu_plugin_get_hwaddr(info, va);
    if (!where || qemu_plugin_hwaddr_is_io(where))
        return;
    uint64_t addr = qemu_plugin_hwaddr_phys_addr(where);
    unsigned shift = qemu_plugin_mem_size_shift(info);
    if (addr > UINT32_MAX || shift > 4 || (addr & 4095) + (1u << shift) > 4096)
        return;
    uint64_t end = addr + (1u << shift);
    for (unsigned i = 0; i < label_count; i++) {
        struct label *l = &labels[i];
        if (addr >= l->base + l->size || end <= l->base)
            continue;
        unsigned lo = addr > l->base ? addr - l->base : 0;
        unsigned hi = end < l->base + l->size ? end - l->base : l->size;
        uint64_t bits = (UINT64_C(1) << hi) - (UINT64_C(1) << lo);
        uint64_t full = (UINT64_C(1) << l->size) - 1;
        uint64_t prev = atomic_fetch_or_explicit(&l->coverage, bits, memory_order_relaxed);
        if (prev != full && (prev | bits) == full)
            fprintf(record, "label %u %" PRIu64 "\n", i, milliseconds());
    }
}

static void mark(unsigned cpu, void *data)
{
    struct region *r = data;
    struct counter *c = qemu_plugin_scoreboard_find(r->counts, cpu);
    uint64_t now = milliseconds();
    if (!c->last_ms || now >= c->last_ms + 250) {
        fprintf(record, "sample %td %" PRIu64 "\n", r - regions, now);
        c->last_ms = now;
    }
    c->pending = 0;
}

static void observe(struct qemu_plugin_tb *block, struct region *r)
{
    qemu_plugin_u64 total = qemu_plugin_scoreboard_u64_in_struct(r->counts, struct counter, total);
    qemu_plugin_u64 pending = qemu_plugin_scoreboard_u64_in_struct(r->counts, struct counter, pending);
    qemu_plugin_register_vcpu_tb_exec_inline_per_vcpu(block, QEMU_PLUGIN_INLINE_ADD_U64, total, 1);
    qemu_plugin_register_vcpu_tb_exec_inline_per_vcpu(block, QEMU_PLUGIN_INLINE_ADD_U64, pending, 1);
    qemu_plugin_register_vcpu_tb_exec_cond_cb(block, mark, QEMU_PLUGIN_CB_NO_REGS,
                                              QEMU_PLUGIN_COND_EQ, total, 1, r);
    qemu_plugin_register_vcpu_tb_exec_cond_cb(block, mark, QEMU_PLUGIN_CB_NO_REGS,
                                              QEMU_PLUGIN_COND_GE, pending, 2048, r);
}

static void release(void)
{
    free(dispatch);
    for (struct region *r = regions; r < regions + REGIONS; r++) {
        if (r->counts)
            qemu_plugin_scoreboard_free(r->counts);
        free(r->code);
    }
    for (int i = 0; i < COUNT; i++) {
        free(programs[i].visited);
        free(programs[i].code);
    }
    if (record)
        fclose(record);
}

static void finish(void *user)
{
    if (dispatch) {
        for (unsigned i = 0; i < egl_count + gl_count; i++) {
            struct api_counter *c = dispatch_slot(api[i].target);
            if (!c)
                c = &api[i].direct;
            bool known = api[i].target && !api[i].incomplete && !c->ambiguous;
            for (unsigned j = 0; known && j < egl_count + gl_count; j++)
                if (i != j && api[i].target == api[j].target)
                    known = false;
            fprintf(record, "api %u %u %" PRIu64 " %" PRIu64 " %" PRIu64 "\n", i, (unsigned)known,
                    (uint64_t)c->calls, (uint64_t)c->first, (uint64_t)c->last);
        }
        fprintf(record, "fbo %u %u %" PRIu64 " %u\n", (unsigned)checks, (unsigned)complete,
                (uint64_t)first_check, (unsigned)unreadable);
    }
    for (struct region *r = regions; r < regions + REGIONS && r->counts; r++) {
        uint64_t count = qemu_plugin_u64_sum(qemu_plugin_scoreboard_u64(r->counts));
        fprintf(record, "total %td %" PRIu64 "\n", r - regions, count);
    }
    release();
}

static void reached(unsigned cpu, void *val)
{
    uintptr_t tag = (uintptr_t)val;
    if (tag == 0) {
        if (cpu == 0 && !atomic_exchange(&started, true))
            fprintf(record, "boot %u\n", atomic_load(&loaders));
        return;
    }
    if (tag == 1) {
        if (cpu < 8 && !atomic_load(&started))
            atomic_fetch_or(&loaders, 1u << cpu);
        return;
    }
    unsigned index = (tag - 2) / LIMIT;
    unsigned offset = (tag - 2) % LIMIT;
    if (!atomic_exchange_explicit(&programs[index].visited[offset], 1, memory_order_relaxed))
        fprintf(record, "%u %u\n", index, offset);
}

static void translated(struct qemu_plugin_tb *block, void *user)
{
    uint64_t pc = qemu_plugin_tb_vaddr(block);
    if (!atomic_load(&started)) {
        if (pc == 0x1170 || pc == 0x36a6)
            qemu_plugin_register_vcpu_tb_exec_cb(block, reached, QEMU_PLUGIN_CB_NO_REGS,
                                                  (void *)(uintptr_t)(pc == 0x1170));
        return;
    }
    struct region *region = NULL;
    uint64_t physical;
    if (regions[0].counts && qemu_plugin_translate_vaddr(pc, &physical)) {
        for (struct region *r = regions; r < regions + REGIONS; r++) {
            if (physical >= r->base && physical - r->base < r->size) {
                region = r;
                break;
            }
        }
    }
    if (!region && (pc < BASE || pc >= BASE + LIMIT))
        return;

    unsigned char sample[BYTES];
    size_t size = 0;
    for (size_t j = 0; j < qemu_plugin_tb_n_insns(block) && size < BYTES; j++) {
        struct qemu_plugin_insn *ins = qemu_plugin_tb_get_insn(block, j);
        if (qemu_plugin_insn_vaddr(ins) != pc + size)
            return;
        size += qemu_plugin_insn_data(ins, sample + size, BYTES - size);
    }
    if (region) {
        uint64_t end;
        if (!size || physical - region->base + size > region->size)
            return;
        if ((physical & 4095) + size > 4096 &&
            (!qemu_plugin_translate_vaddr(pc + size - 1, &end) || end != physical + size - 1))
            return;
        if (memcmp(sample, region->code + (physical - region->base), size))
            return;
        if (size == BYTES)
            observe(block, region);
        if (region == &regions[GTF2]) {
            bool mapped = pc == BASE + physical - region->base;
            for (size_t j = 0; j < qemu_plugin_tb_n_insns(block); j++) {
                struct qemu_plugin_insn *ins = qemu_plugin_tb_get_insn(block, j);
                qemu_plugin_register_vcpu_mem_cb(ins, label_read, QEMU_PLUGIN_CB_NO_REGS, QEMU_PLUGIN_MEM_R, NULL);
                if (mapped)
                    observe_graphics(ins, pc);
            }
        }
        return;
    }
    if (size != BYTES)
        return;

    int match = -1;
    unsigned offset = pc - BASE;
    for (int i = 0; i < COUNT; i++) {
        if (offset + BYTES > programs[i].size || memcmp(sample, programs[i].code + offset, BYTES))
            continue;
        if (match >= 0)
            return;
        match = i;
    }
    if (match >= 0) {
        uintptr_t tag = 2 + match * LIMIT + offset;
        qemu_plugin_register_vcpu_tb_exec_cb(block, reached, QEMU_PLUGIN_CB_NO_REGS, (void *)tag);
    }
}

QEMU_PLUGIN_EXPORT int qemu_plugin_install(qemu_plugin_id_t id, const qemu_info_t *info,
                                          int argc, char **argv)
{
    if (!info->system_emulation || strcmp(info->target_name, "x86_64") ||
        (argc && (argc != 1 || strcmp(argv[0], "hmi=on"))))
        return -1;
    FILE *f = fopen("programs", "rb");
    if (!f)
        return -1;
    for (int i = 0; i < COUNT; i++) {
        uint32_t size;
        if (fread(&size, sizeof(size), 1, f) != 1 || size < BYTES || size > LIMIT)
            goto invalid;
        programs[i].size = size;
        programs[i].visited = calloc(size, sizeof(atomic_uchar));
        programs[i].code = malloc(size);
        if (!programs[i].code || !programs[i].visited ||
            fread(programs[i].code, 1, size, f) != size)
            goto invalid;
    }
    if (argc) {
        for (struct region *r = regions; r < regions + REGIONS; r++) {
            if (fread(&r->base, sizeof(r->base), 1, f) != 1 ||
                fread(&r->size, sizeof(r->size), 1, f) != 1 ||
                r->size < BYTES || r->size > 48 * 1024 * 1024)
                goto invalid;
            r->code = malloc(r->size);
            if (!r->code || fread(r->code, 1, r->size, f) != r->size)
                goto invalid;
            r->counts = qemu_plugin_scoreboard_new(sizeof(struct counter));
        }
        if (fread(&label_count, sizeof(label_count), 1, f) != 1 ||
            !label_count || label_count > MAX_LABELS)
            goto invalid;
        for (struct label *l = labels; l < labels + label_count; l++) {
            if (fread(&l->base, sizeof(l->base), 1, f) != 1 ||
                fread(&l->size, sizeof(l->size), 1, f) != 1 ||
                !l->size || l->size >= 64 || l->base < regions[GTF2].base ||
                (uint64_t)l->base + l->size > (uint64_t)regions[GTF2].base + regions[GTF2].size)
                goto invalid;
            /* A 1..16 byte load can start before the label. The low twelve
             * address bits are identical before and after paging. */
            for (uint32_t j = l->base - 15; j < l->base + l->size; j++)
                candidate[j & 4095] = true;
        }
        if (fread(&dispatch_start, 4, 1, f) != 1 || fread(&dispatch_size, 4, 1, f) != 1 ||
            dispatch_start < BASE || dispatch_start % 16 || !dispatch_size ||
            (uint64_t)dispatch_start - BASE + dispatch_size > regions[GTF2].size)
            goto invalid;
        if (fread(&egl_count, 4, 1, f) != 1 || fread(&gl_count, 4, 1, f) != 1 ||
            !egl_count || egl_count >= MAX_APIS || !gl_count || gl_count > MAX_APIS - egl_count ||
            fread(&check_site, 4, 1, f) != 1 || check_site < BASE ||
            check_site - BASE >= regions[GTF2].size)
            goto invalid;
        api_site[check_site & 4095] = true;
        for (unsigned i = 0; i < egl_count + gl_count; i++) {
            if (fread(&api[i].site, 4, 1, f) != 1 || api[i].site < BASE ||
                api[i].site - BASE >= regions[GTF2].size)
                goto invalid;
            api_site[api[i].site & 4095] = true;
            if (i < egl_count)
                api[i].target = api[i].site;
        }
        dispatch = calloc((dispatch_size + 15) / 16, sizeof(*dispatch));
        if (!dispatch)
            goto invalid;
    }
    if (fgetc(f) != EOF || ferror(f))
        goto invalid;
    fclose(f);
    record = fopen("matches", "wx");
    if (!record) {
        release();
        return -1;
    }
    setbuf(record, NULL);
    if (argc) {
        fprintf(record, "profile %" PRIu64 "\n", milliseconds());
        qemu_plugin_register_vcpu_init_cb(id, init_graphics, NULL);
    }
    qemu_plugin_register_atexit_cb(id, finish, NULL);
    qemu_plugin_register_vcpu_tb_trans_cb(id, translated, NULL);
    return 0;

invalid:
    fclose(f);
    release();
    return -1;
}
