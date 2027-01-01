/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Passive GLES trace for SW0088. Match INTEGRITY load, instruction bytes,
 * resolved function pointer, and the calling thread's actual stack. */
#include <qemu-plugin.h>
#include <inttypes.h>
#include <stdio.h>
#include <string.h>
#include <time.h>

QEMU_PLUGIN_EXPORT int qemu_plugin_version = QEMU_PLUGIN_VERSION;
enum { CPUS = 8, LIMIT = 8192, SLOTS = 16384, MAX_BYTES = 64 << 20 };
enum { R11, RSP, RAX, R15, ARG0, XMM0 = ARG0 + 6 };
static const char *regnames[] = {"r11","rsp","rax","r15","rdi","rsi","rdx","rcx",
                                 "r8","r9","xmm0","xmm1","xmm2","xmm3"};
typedef struct {
    struct qemu_plugin_register *regs[G_N_ELEMENTS(regnames)];
    GByteArray *buf;
} Cpu;
typedef struct Site {
    uint32_t va, pa;
    uint8_t bytes[16];
    char name[64];
    struct Site *next;
} Site;
typedef struct {
    uint64_t sp, args[10], index;
    uint32_t pc;
    const char *name;
} Active;
static Cpu cpus[CPUS];
static Site sites[LIMIT], *buckets[SLOTS];
static Active pending[32];
static GHashTable *names;
static GMutex lock;
static FILE *stream;
static unsigned frames, limit, missing, overlap, errors, alignment = 4;
static uint64_t seq, total, mapped[2], map_size[2];

static uint64_t timestamp(void)
{
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (uint64_t)t.tv_sec * 1000000 + t.tv_nsec / 1000;
}

static void init(unsigned index, void *unused)
{
    if (index >= CPUS)
        return;
    Cpu *c = &cpus[index];
    c->buf = g_byte_array_new();
    GArray *regs = qemu_plugin_get_registers();
    for (unsigned i = 0; i < regs->len; ++i) {
        qemu_plugin_reg_descriptor *r = &g_array_index(regs, qemu_plugin_reg_descriptor, i);
        for (size_t j = 0; j < G_N_ELEMENTS(regnames); ++j)
            if (!strcmp(r->name, regnames[j]))
                c->regs[j] = r->handle;
    }
    g_array_free(regs, true);
}

static uint64_t reg(Cpu *c, unsigned index)
{
    uint64_t value;
    g_byte_array_set_size(c->buf, 0);
    if (!c->regs[index] || !qemu_plugin_read_register(c->regs[index], c->buf) ||
        c->buf->len < sizeof(value))
        return UINT64_MAX;
    memcpy(&value, c->buf->data, sizeof(value));
    return GUINT64_FROM_LE(value);
}

static bool memory(Cpu *c, uint64_t addr, uint64_t bytes)
{
    /* User memory only, never touch a physical I/O mapping. */
    if (!bytes || bytes > MAX_BYTES || addr < 0x10000 ||
        (addr > 0x80000000 - bytes &&
         (addr < 0x100000000ULL || addr > 0x110000000ULL - bytes)))
        return false;
    for (uint64_t page = addr & ~4095ULL; page < addr + bytes; page += 4096) {
        uint64_t pa;
        if (!qemu_plugin_translate_vaddr(page, &pa) || pa >= 0x80000000)
            return false;
    }
    return qemu_plugin_read_memory_vaddr(addr, c->buf, bytes);
}

static void payload(Cpu *c, uint64_t addr, uint64_t bytes, bool text)
{
    if (!addr || !bytes) {
        fputs(" 0\n", stream);
        return;
    }
    uint64_t first = text ? MIN(bytes, 4096 - (addr & 4095)) : bytes;
    if (total + bytes > (512ULL << 20) || !memory(c, addr, first)) {
        ++missing;
        fputs(" -1\n", stream);
        return;
    }
    if (text) {
        uint8_t *end = memchr(c->buf->data, 0, first);
        if (!end && first < bytes && memory(c, addr, bytes))
            end = memchr(c->buf->data, 0, bytes);
        if (!end) {
            ++missing;
            fputs(" -1\n", stream);
            return;
        }
        bytes = end - c->buf->data + 1;
    }
    total += bytes;
    fprintf(stream, " %" PRIu64 "\n", bytes);
    if (fwrite(c->buf->data, 1, bytes, stream) != bytes)
        ++errors;
}

static unsigned pixel_size(uint32_t format, uint32_t type)
{
    if (type == 0x8363 || type == 0x8033 || type == 0x8034)
        return 2;
    if (type == 0x8367 || type == 0x84fa)
        return 4;
    unsigned channels;
    switch (format) {
    case 0x1903: case 0x1906: case 0x1909: channels = 1; break;
    case 0x190a: case 0x8227: channels = 2; break;
    case 0x1907: channels = 3; break;
    case 0x1908: case 0x80e1: channels = 4; break;
    default: return 0;
    }
    return channels * (type == 0x1401 ? 1 : type == 0x140b ? 2 : type == 0x1406 ? 4 : 0);
}

static void inputs(Cpu *c, Active *call)
{
    const char *name = call->name;
    uint64_t *a = call->args;
    uint64_t addr = 0, bytes = 0;
    if (!strcmp(name, "glProgramBinary") || !strcmp(name, "glProgramBinaryOES")) {
        addr = a[2]; bytes = (uint32_t)a[3];
    } else if (!strcmp(name, "glBufferData")) {
        addr = a[2]; bytes = a[1];
    } else if (!strcmp(name, "glBufferSubData")) {
        addr = a[3]; bytes = a[2];
    } else if (!strcmp(name, "glDrawBuffers") || !strcmp(name, "glDeleteBuffers") ||
               !strcmp(name, "glDeleteTextures") || !strcmp(name, "glDeleteVertexArrays") ||
               !strcmp(name, "glDeleteFramebuffers") || !strcmp(name, "glDeleteRenderbuffers")) {
        addr = a[1]; bytes = 4ULL * (uint32_t)a[0];
    } else if (!strcmp(name, "glGetUniformLocation") || !strcmp(name, "glGetAttribLocation")) {
        payload(c, a[1], 256, true);
        return;
    } else if (g_str_has_prefix(name, "glUniformMatrix") && name[15] >= '2' && name[15] <= '4') {
        unsigned dim = name[15] - '0';
        addr = a[3]; bytes = 4ULL * dim * dim * (uint32_t)a[1];
    } else if (g_str_has_prefix(name, "glUniform") && name[9] >= '1' && name[9] <= '4' &&
               g_str_has_suffix(name, "v")) {
        addr = a[2]; bytes = 4ULL * (name[9] - '0') * (uint32_t)a[1];
    } else if (!strcmp(name, "glPixelStorei") && a[0] == 0xcf5 &&
               (a[1] == 1 || a[1] == 2 || a[1] == 4 || a[1] == 8)) {
        alignment = a[1];
    } else if (!strcmp(name, "glCompressedTexSubImage2D")) {
        addr = a[8]; bytes = (uint32_t)a[7];
    } else if (!strcmp(name, "glTexSubImage2D") || !strcmp(name, "glTexImage2D")) {
        unsigned start = !strcmp(name, "glTexSubImage2D") ? 4 : 3;
        uint64_t row = (uint32_t)a[start] * (uint64_t)pixel_size(a[6], a[7]);
        uint32_t height = a[start+1];
        addr = a[8];
        if (addr && height) {
            bytes = row && row <= MAX_BYTES && height <= 16384 ?
                    (height - 1) * ((row + alignment - 1) & ~(uint64_t)(alignment - 1)) + row :
                    MAX_BYTES + 1;
        }
    } else if (!strcmp(name, "glDrawElements") && a[3] >= 0x10000) {
        unsigned size = a[2] == 0x1401 ? 1 : a[2] == 0x1403 ? 2 : 4;
        addr = a[3]; bytes = (uint64_t)size * (uint32_t)a[1];
    } else if (!strcmp(name, "glUnmapBuffer")) {
        unsigned index = a[0] == 0x8893;
        addr = mapped[index]; bytes = map_size[index];
        mapped[index] = map_size[index] = 0;
    } else if (call->pc == 0x11fa097 && !strcmp(name, "glClearColor")) {
        addr = reg(c, R15); bytes = 16;
    } else if (call->pc == 0x11f9272 && !strcmp(name, "glUniform1f")) {
        addr = reg(c, RAX); bytes = 4;
    }
    payload(c, addr, bytes, false);
}

static void returned(Cpu *c, uint32_t pc, uint64_t sp)
{
    for (unsigned i = 0; i < G_N_ELEMENTS(pending); i++) {
        Active *call = pending + i;
        if (!call->name || call->sp != sp || call->pc + 3 != pc)
            continue;
        uint64_t value = reg(c, RAX), addr = 0, bytes = 0;
        uint64_t *a = call->args;
        const char *name = call->name;
        fprintf(stream, "R %" PRIu64 " %" PRIu64 " %" PRIx64, call->index, timestamp(), value);
        if (g_str_has_prefix(name, "glGen") && !g_str_has_prefix(name, "glGenerate")) {
            addr = a[1]; bytes = 4ULL * (uint32_t)a[0];
        } else if (!strcmp(name, "glGetProgramiv") || !strcmp(name, "glGetShaderiv")) {
            addr = a[2]; bytes = 4;
        } else if (!strcmp(name, "glMapBufferRange")) {
            unsigned index = a[0] == 0x8893;
            mapped[index] = value; map_size[index] = a[2];
        }
        payload(c, addr, bytes, false);
        if (!strcmp(name, "eselSwap"))
            ++frames;
        call->name = NULL;
        return;
    }
}

static void observe(unsigned cpu, void *data)
{
    if (cpu >= CPUS)
        return;
    Cpu *c = cpus + cpu;
    Site *site = data;
    g_mutex_lock(&lock);
    if (frames >= limit || seq >= 2000000)
        goto done;
    if (site->name[0] == 'g') {
        uint64_t entry = reg(c, RAX);
        if (entry && entry < 0x2910000) {
            const char *alias = g_hash_table_lookup(names, GSIZE_TO_POINTER(entry));
            if (!alias || strlen(site->name) < strlen(alias))
                g_hash_table_insert(names, GSIZE_TO_POINTER(entry), site->name);
        }
        goto done;
    }
    uint64_t sp = reg(c, RSP);
    if (site->name[0] == 'R') {
        returned(c, site->va, sp);
        goto done;
    }
    uint64_t target = reg(c, R11);
    const char *name = site->va == 0x11b3a08 ? "eselSwap" :
                       g_hash_table_lookup(names, GSIZE_TO_POINTER(target));
    if (!name)
        goto done;
    Active *call = NULL;
    for (unsigned i = 0; i < G_N_ELEMENTS(pending); i++) {
        if (pending[i].name && pending[i].sp == sp) {
            ++overlap;
            call = pending + i;
            break;
        }
        if (!pending[i].name)
            call = pending + i;
    }
    if (!call) {
        ++errors;
        goto done;
    }
    *call = (Active){ .index = ++seq, .pc = site->va, .sp = sp, .name = name };
    fprintf(stream, "E %" PRIu64 " %" PRIu64 " %u %x %s %" PRIx64 " %" PRIx64,
            seq, timestamp(), cpu, site->va, name, sp, target);
    for (int i = 0; i < 6; ++i)
        call->args[i] = reg(c, ARG0 + i);
    if (memory(c, sp, 32))
        for (int i = 0; i < 4; ++i) {
            uint64_t v;
            memcpy(&v, c->buf->data + 8*i, 8);
            call->args[i+6] = GUINT64_FROM_LE(v);
        }
    else
        ++errors;
    for (int i = 0; i < 10; ++i)
        fprintf(stream, " %" PRIx64, call->args[i]);
    for (int i = 0; i < 4; ++i)
        fprintf(stream, " %x", (unsigned)reg(c, XMM0 + i));
    inputs(c, call);
done:
    g_mutex_unlock(&lock);
}

static void translate(struct qemu_plugin_tb *tb, void *unused)
{
    uint64_t start = qemu_plugin_tb_vaddr(tb);
    if (start < 0x119f000 || start >= 0x1210000)
        return;
    for (size_t i = 0; i < qemu_plugin_tb_n_insns(tb); i++) {
        struct qemu_plugin_insn *ins = qemu_plugin_tb_get_insn(tb, i);
        uint64_t pc = qemu_plugin_insn_vaddr(ins);
        for (Site *s = buckets[pc % SLOTS]; s; s = s->next) {
            uint64_t pa;
            uint8_t bytes[16];
            size_t n = qemu_plugin_insn_size(ins);
            if (s->va != pc || !n || n > sizeof(bytes) ||
                !qemu_plugin_translate_vaddr(pc, &pa) || s->pa != pa ||
                qemu_plugin_insn_data(ins, bytes, n) != n || memcmp(bytes, s->bytes, n) ||
                ((pc & 4095) + n > 4096 &&
                 (!qemu_plugin_translate_vaddr(pc+n-1, &pa) || pa != s->pa+n-1)))
                continue;
            qemu_plugin_register_vcpu_insn_exec_cb(ins, observe, QEMU_PLUGIN_CB_R_REGS, s);
        }
    }
}

static void finish(void *unused)
{
    unsigned active = 0;
    for (unsigned i = 0; i < G_N_ELEMENTS(pending); ++i)
        active += pending[i].name != NULL;
    fprintf(stream, "F %" PRIu64 " %u %u %u %u %u %u %" PRIu64 "\n", seq, frames,
            missing, overlap, errors, active, g_hash_table_size(names), total);
    fclose(stream);
    for (unsigned i = 0; i < CPUS; ++i)
        if (cpus[i].buf)
            g_byte_array_free(cpus[i].buf, true);
    g_hash_table_unref(names);
    g_mutex_clear(&lock);
}

QEMU_PLUGIN_EXPORT int qemu_plugin_install(qemu_plugin_id_t id, const qemu_info_t *info,
                                          int argc, char **argv)
{
    if (!info->system_emulation || strcmp(info->target_name, "x86_64") ||
        argc != 1 || sscanf(argv[0], "frames=%u", &limit) != 1 || !limit || limit > 12000)
        return -1;
    FILE *f = fopen("gles.sites", "rb");
    if (!f)
        return -1;
    size_t count = fread(sites, sizeof(Site) - sizeof(void *), 1, f);
    /* Each on-disk entry excludes the linked-list pointer. */
    unsigned used = 0;
    while (count && used < LIMIT) {
        Site *s = sites + used++;
        if (s->name[63] || !s->va || s->va >= 0x1210000)
            break;
        s->next = buckets[s->va % SLOTS];
        buckets[s->va % SLOTS] = s;
        if (used == LIMIT)
            break;
        count = fread(sites + used, sizeof(Site) - sizeof(void *), 1, f);
    }
    bool ok = used && feof(f) && !ferror(f);
    fclose(f);
    if (!ok || !(stream = fopen("gles.trace", "wx")))
        return -1;
    fputs("J285GL1\n", stream);
    names = g_hash_table_new(g_direct_hash, g_direct_equal);
    qemu_plugin_register_vcpu_init_cb(id, init, NULL);
    qemu_plugin_register_vcpu_tb_trans_cb(id, translate, NULL);
    qemu_plugin_register_atexit_cb(id, finish, NULL);
    return 0;
}
