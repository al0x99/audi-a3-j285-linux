/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Read-only SW0088 observation. The lab passes a table built from the pinned
 * image. A virtual address on its own is ambiguous across INTEGRITY tasks. */
#include <qemu-plugin.h>
#include <inttypes.h>
#include <stdatomic.h>
#include <stdio.h>
#include <string.h>
#include <time.h>

QEMU_PLUGIN_EXPORT int qemu_plugin_version = QEMU_PLUGIN_VERSION;
enum { CAP = 640, CPUS = 8, SLOTS = 4096, MAX_REGS = 6, MEMORY = 255, PREFIX = 512 };
static const char *names[] = {"rax", "rbx", "rcx", "rdx", "rdi", "rsi", "rsp",
                              "r8", "r9", "r11", "r12", "r13", "r14", "r15"};
static struct qemu_plugin_register *handles[CPUS][G_N_ELEMENTS(names)];
typedef struct Site {
    uint32_t va, pa;
    uint8_t bytes[16], regs[MAX_REGS];
    atomic_uint_fast64_t calls, last, last_second;
    atomic_uint translated, rejected;
    struct Site *next;
} Site;
static Site sites[CAP], *index_by_pc[SLOTS];
static unsigned count;
static FILE *out;
static uint64_t origin;
static uint32_t trigger;
static atomic_bool following;
static FILE *flow;
typedef struct {
    uint64_t ticks, next;
    uint32_t pc[65536], at[65536];
    unsigned used;
} Path;
static Path paths[CPUS];
static atomic_uint_fast64_t loader[CPUS], stage2;

static uint64_t now_us(void)
{
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (uint64_t)t.tv_sec * 1000000 + t.tv_nsec / 1000;
}

static void init(unsigned cpu, void *unused)
{
    if (cpu >= CPUS)
        return;
    GArray *regs = qemu_plugin_get_registers();
    for (unsigned i = 0; i < regs->len; i++) {
        qemu_plugin_reg_descriptor *r = &g_array_index(regs, qemu_plugin_reg_descriptor, i);
        for (size_t j = 0; j < G_N_ELEMENTS(names); j++)
            if (!strcmp(r->name, names[j]))
                handles[cpu][j] = r->handle;
    }
    g_array_free(regs, true);
}

/* Preserve every count, a bounded prefix and one sample per active second.
 * The summary records reachability separately from translation and match. */
static uint64_t sample(Site *s, uint64_t now)
{
    uint64_t n = 1 + atomic_fetch_add_explicit(&s->calls, 1, memory_order_relaxed);
    uint_fast64_t last = s->last, second = s->last_second;
    while (now > last && !atomic_compare_exchange_weak(&s->last, &last, now)) {}
    uint64_t bucket = (now - origin) / 1000000;
    while (bucket > second)
        if (atomic_compare_exchange_weak(&s->last_second, &second, bucket))
            return n;
    /* Capture every return for the full duration of a sustained rendering
     * trial. The site table also pins the physical page and instruction. */
    if (n <= 65536 && (s->va == 0x11b3a08 || s->va == 0x1c4d702 ||
                       s->va == 0x11b3a0b || s->va == 0x1c4d707 ||
                       s->va == 0x30195 || s->va == 0x335be || s->va == 0x27d97 ||
                       (s->va >= 0x1dada4e && s->va <= 0x1daf34f) ||
                       s->va == 0x160afca || s->va == 0x160c190 ||
                       s->va == 0x1237f3d || s->va == 0x116858a ||
                       s->va == 0x116832a || s->va == 0x1168526 ||
                       s->va == 0x11f646c || s->va == 0x11f646f ||
                       s->va == 0x11649ee || s->va == 0x11649f1 ||
                       s->va == 0x1166d6d || s->va == 0x375c3 ||
                       s->va == 0x31a39 || s->va == 0x31a52 ||
                       s->va == 0x3360a || s->va == 0x2fe65 ||
                       s->va == 0x39fac5 || s->va == 0x39fad2 ||
                       s->va == 0x39fa32 || s->va == 0xde75c4 ||
                       s->va == 0xde75e9 ||
                       s->va == 0x1166a80 || s->va == 0x1166ab4 ||
                       s->va == 0x1166fea || s->va == 0x1167037 ||
                       s->va == 0x1167071 || s->va == 0x3a951 ||
                       s->va == 0x1d308f3 || s->va == 0x1d403f4 ||
                       s->va == 0x1d405e9 || s->va == 0x1d29d03)) {
        return n;
    }
    return n <= PREFIX ? n : 0;
}

static void hit(unsigned cpu, void *data)
{
    Site *s = data;
    if (trigger && s->pa == trigger)
        atomic_store_explicit(&following, true, memory_order_relaxed);
    uint64_t now = now_us(), n = sample(s, now);
    if (!n)
        return;
    char values[192] = "";
    size_t off = 0;
    if (s->regs[0]) {
        GByteArray *buf = g_byte_array_new();
        for (unsigned i = 0; i < MAX_REGS && s->regs[i]; i++) {
            unsigned reg = s->regs[i] - 1;
            uint64_t value;
            g_byte_array_set_size(buf, 0);
            if (cpu >= CPUS || !handles[cpu][reg] ||
                !qemu_plugin_read_register(handles[cpu][reg], buf) || buf->len != sizeof(value)) {
                off += snprintf(values + off, sizeof(values) - off, " ?");
            } else {
                memcpy(&value, buf->data, sizeof(value));
                off += snprintf(values + off, sizeof(values) - off, " %" PRIx64, GUINT64_FROM_LE(value));
            }
        }
        g_byte_array_free(buf, true);
    }
    fprintf(out, "pc %td %" PRIu64 " %u %" PRIu64 "%s\n", s - sites, now, cpu, n, values);
}

static void accessed(unsigned cpu, qemu_plugin_meminfo_t info, uint64_t va, void *data)
{
    Site *s = data;
    uint64_t now = now_us(), n = sample(s, now);
    if (!n)
        return;
    qemu_plugin_mem_value val = qemu_plugin_mem_get_value(info);
    uint64_t value;
    switch (val.type) {
    case QEMU_PLUGIN_MEM_VALUE_U8: value = val.data.u8; break;
    case QEMU_PLUGIN_MEM_VALUE_U16: value = val.data.u16; break;
    case QEMU_PLUGIN_MEM_VALUE_U32: value = val.data.u32; break;
    case QEMU_PLUGIN_MEM_VALUE_U64: value = val.data.u64; break;
    default: value = 0; break;
    }
    struct qemu_plugin_hwaddr *hw = qemu_plugin_get_hwaddr(info, va);
    uint64_t phys = hw ? qemu_plugin_hwaddr_phys_addr(hw) : UINT64_MAX;
    const char *dev = hw && qemu_plugin_hwaddr_is_io(hw) ?
                      qemu_plugin_hwaddr_device_name(hw) : (hw ? "ram" : "unknown");
    fprintf(out, "%s %td %" PRIu64 " %u %" PRIu64 " %" PRIx64 " %u %" PRIx64
            " %" PRIx64 " %s\n",
            qemu_plugin_mem_is_store(info) ? "wr" : "rd", s - sites, now, cpu, n, va,
            1u << qemu_plugin_mem_size_shift(info), value, phys, dev ? dev : "unknown");
}

static void boot(unsigned cpu, void *data)
{
    uint_fast64_t zero = 0;
    if (cpu < CPUS && (!data || !cpu))
        atomic_compare_exchange_strong(data ? &stage2 : loader + cpu, &zero, now_us());
}

/* Optional diagnostic, bounded per CPU. The high nibble is a load index.
 * A translated block may cover several calls. Never infer return values here. */
static void follow(unsigned cpu, void *data)
{
    if (cpu >= CPUS || !atomic_load_explicit(&following, memory_order_relaxed))
        return;
    Path *p = paths + cpu;
    if (++p->ticks <= 60000 || p->ticks == p->next) {
        if (p->used < G_N_ELEMENTS(p->pc)) {
            p->pc[p->used] = (uintptr_t)data;
            p->at[p->used++] = now_us() - origin;
        }
        p->next = p->ticks + 4096;
    }
}

static void translate(struct qemu_plugin_tb *tb, void *unused)
{
    uint64_t start = qemu_plugin_tb_vaddr(tb), phys;
    if ((start == 0x1170 || start == 0x36a6) && !atomic_load(&stage2))
        qemu_plugin_register_vcpu_tb_exec_cb(tb, boot, QEMU_PLUGIN_CB_NO_REGS,
                                             (void *)(uintptr_t)(start == 0x36a6));
    if (trigger && start >= 0x10000 && start < 0x2910000 &&
        qemu_plugin_translate_vaddr(start, &phys)) {
        unsigned region = 0;
        if (phys == start - 0x10000 + 0x2ab4a000 && phys < 0x2d449030)
            region = 1;
        else if (phys == start - 0x10000 + 0x2a5a4000 && phys < 0x2a5d2650)
            region = 2;
        else if (phys == start - 0x10000 + 0x2a6da000 && phys < 0x2a918288)
            region = 3;
        if (region)
            qemu_plugin_register_vcpu_tb_exec_cb(tb, follow, QEMU_PLUGIN_CB_NO_REGS,
                (void *)(uintptr_t)(start | ((uint64_t)region << 28)));
    }
    for (size_t i = 0; i < qemu_plugin_tb_n_insns(tb); i++) {
        struct qemu_plugin_insn *ins = qemu_plugin_tb_get_insn(tb, i);
        uint64_t pc = qemu_plugin_insn_vaddr(ins);
        for (Site *s = index_by_pc[pc % SLOTS]; s; s = s->next) {
            uint64_t pa, end;
            if (s->va != pc || !qemu_plugin_translate_vaddr(pc, &pa) || pa != s->pa)
                continue;
            uint8_t bytes[16];
            size_t len = qemu_plugin_insn_size(ins);
            if (!len || len > sizeof(bytes) || qemu_plugin_insn_data(ins, bytes, len) != len ||
                memcmp(bytes, s->bytes, len) ||
                ((pc % 4096) + len > 4096 &&
                 (!qemu_plugin_translate_vaddr(pc + len - 1, &end) || end != pa + len - 1))) {
                atomic_fetch_add(&s->rejected, 1);
                continue;
            }
            atomic_fetch_add(&s->translated, 1);
            if (s->regs[0] == MEMORY) {
                qemu_plugin_register_vcpu_mem_cb(ins, accessed, QEMU_PLUGIN_CB_NO_REGS,
                                                  QEMU_PLUGIN_MEM_RW, s);
            } else {
                qemu_plugin_register_vcpu_insn_exec_cb(ins, hit,
                    s->regs[0] ? QEMU_PLUGIN_CB_R_REGS : QEMU_PLUGIN_CB_NO_REGS, s);
            }
        }
    }
}

static void finish(void *unused)
{
    for (unsigned i = 0; i < CPUS; i++) {
        if (loader[i])
            fprintf(out, "boot %u %" PRIu64 "\n", i, (uint64_t)loader[i]);
        if (flow) {
            Path *p = &paths[i];
            fprintf(flow, "cpu %u %" PRIu64 " %u\n", i, p->ticks, p->used);
            for (unsigned j = 0; j < p->used; j++)
                fprintf(flow, "%u %u %x\n", p->at[j], p->pc[j] >> 28,
                        p->pc[j] & 0x0fffffff);
        }
    }
    if (flow)
        fclose(flow);
    if (stage2)
        fprintf(out, "boot 8 %" PRIu64 "\n", (uint64_t)stage2);
    for (unsigned i = 0; i < count; i++) {
        Site *s = &sites[i];
        fprintf(out, "sum %u %" PRIu64 " %" PRIu64 " %u %u\n", i,
                (uint64_t)s->calls, (uint64_t)s->last, (unsigned)s->translated, (unsigned)s->rejected);
    }
    fprintf(out, "end %" PRIu64 "\n", now_us());
    fclose(out);
}

QEMU_PLUGIN_EXPORT int qemu_plugin_install(qemu_plugin_id_t id, const qemu_info_t *info,
                                          int argc, char **argv)
{
    if (!info->system_emulation || strcmp(info->target_name, "x86_64") || argc > 1)
        return -1;
    if (argc && (sscanf(argv[0], "flow=%x", &trigger) != 1 || !trigger ||
                 !(flow = fopen("flow.trace", "wx"))))
        return -1;
    FILE *f = fopen("lifecycle.sites", "rb");
    if (!f)
        return -1;
    if (fread(&count, 4, 1, f) != 1 || !count || count > CAP)
        goto failed;
    for (Site *s = sites; s < sites + count; s++) {
        if (fread(&s->va, 4, 1, f) != 1 || fread(&s->pa, 4, 1, f) != 1 ||
            fread(s->bytes, 16, 1, f) != 1 || fread(s->regs, MAX_REGS, 1, f) != 1)
            goto failed;
        if (s->regs[0] != MEMORY)
            for (unsigned j = 0; j < MAX_REGS; j++)
                if (s->regs[j] > G_N_ELEMENTS(names))
                    goto failed;
        s->next = index_by_pc[s->va % SLOTS];
        index_by_pc[s->va % SLOTS] = s;
    }
    if (fgetc(f) != EOF || ferror(f))
        goto failed;
    fclose(f);
    out = fopen("lifecycle.trace", "wx");
    if (!out)
        return -1;
    origin = now_us();
    fprintf(out, "origin %" PRIu64 " %u\n", origin, PREFIX);
    fflush(out);
    qemu_plugin_register_vcpu_init_cb(id, init, NULL);
    qemu_plugin_register_vcpu_tb_trans_cb(id, translate, NULL);
    qemu_plugin_register_atexit_cb(id, finish, NULL);
    return 0;
failed:
    fclose(f);
    return -1;
}
