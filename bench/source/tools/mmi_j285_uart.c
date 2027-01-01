/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Observe the 0088 loader's entry points and first Broxton UART.
 * TCG only. No receive path and no writes to the guest. */
#include <qemu-plugin.h>
#include <stdatomic.h>
#include <stdio.h>
#include <string.h>

QEMU_PLUGIN_EXPORT int qemu_plugin_version = QEMU_PLUGIN_VERSION;
static FILE *console;
static atomic_uint loaders;
static atomic_bool entered;
static unsigned remaining = 128 * 1024;

static void checkpoint(unsigned cpu, void *point)
{
    switch ((uintptr_t)point) {
    case 0x403f: /* Multiboot _start */
        if (cpu == 0)
            atomic_store(&entered, true);
        break;
    case 0x1170: /* setup_image */
        if (atomic_load(&entered) && cpu < 8)
            atomic_fetch_or(&loaders, 1u << cpu);
        break;
    case 0x36a6: /* switchto32andboot */
        if (cpu == 0 && atomic_exchange(&entered, false)) {
            FILE *status = fopen("loader-cores", "wx");
            if (status) {
                fprintf(status, "%u\n", atomic_load(&loaders));
                fclose(status);
            }
        }
        break;
    }
}

static void uart_write(unsigned cpu, qemu_plugin_meminfo_t info, uint64_t va, void *user)
{
    if (va & 4095)
        return;
    struct qemu_plugin_hwaddr *hw = qemu_plugin_get_hwaddr(info, va);
    if (!hw || qemu_plugin_hwaddr_phys_addr(hw) != 0xfc000000ULL)
        return;
    qemu_plugin_mem_value value = qemu_plugin_mem_get_value(info);
    if (value.type == QEMU_PLUGIN_MEM_VALUE_U8) {
        flockfile(console);
        if (remaining) {
            fputc(value.data.u8, console);
            --remaining;
        }
        funlockfile(console);
    }
}

static void translated(struct qemu_plugin_tb *block, void *user)
{
    uintptr_t pc = qemu_plugin_tb_vaddr(block);
    if (pc == 0x403f || pc == 0x1170 || pc == 0x36a6)
        qemu_plugin_register_vcpu_tb_exec_cb(block, checkpoint, QEMU_PLUGIN_CB_NO_REGS, (void *)pc);
    size_t count = qemu_plugin_tb_n_insns(block);
    for (size_t i = 0; i < count; ++i) {
        qemu_plugin_register_vcpu_mem_cb(qemu_plugin_tb_get_insn(block, i), uart_write,
                                        QEMU_PLUGIN_CB_NO_REGS, QEMU_PLUGIN_MEM_W, NULL);
    }
}

QEMU_PLUGIN_EXPORT int qemu_plugin_install(qemu_plugin_id_t id, const qemu_info_t *info,
                                          int argc, char **argv)
{
    if (!info->system_emulation || strcmp(info->target_name, "x86_64") || argc)
        return -1;
    console = fopen("uart-screen", "wbx");
    if (!console)
        return -1;
    setbuf(console, NULL);
    qemu_plugin_register_vcpu_tb_trans_cb(id, translated, NULL);
    return 0;
}
