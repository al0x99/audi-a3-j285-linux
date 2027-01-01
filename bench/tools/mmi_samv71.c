/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Minimal offline Cortex-M7 board for the local SAMV71 Ethernet companion. */
#include "qemu/osdep.h"
#include "qemu/units.h"
#include "qemu/timer.h"
#include "qapi/error.h"
#include "qemu/error-report.h"
#include "hw/arm/boot.h"
#include "hw/arm/machines-qom.h"
#include "hw/arm/armv7m.h"
#include "hw/core/boards.h"
#include "hw/core/qdev-properties.h"
#include "hw/core/qdev-clock.h"
#include "hw/core/irq.h"
#include "chardev/char-fe.h"
#include "system/address-spaces.h"
#include "system/system.h"
#include "mmi_usb_link.h"
#include "hw/net/mii.h"

#define PMC   0xe0600u
#define UART  0xe0800u
#define DMA   0x78000u
#define GMAC  0x50000u
#define USBHS 0x38000u
#define REG(s, offset) ((s)->regs[(offset) >> 2])

typedef struct Companion Companion;
typedef struct {
    Companion *s;
    QEMUTimer *timer;
    int64_t start;
    unsigned n;
} Channel;

struct Companion {
    Channel tc[6];
    QEMUTimer *tx;
    uint8_t *sram;
    ARMv7MState arm;
    MemoryRegion flash, alias, io, fifo, info;
    CharFrontend serial, usb;
    MmiPacket packet;
    uint8_t banks[10][512];
    unsigned pushed[10];
    uint16_t phy[32], mdio_regs[0x500];
    uint16_t reg_addr;
    uint32_t tx_index, sent_frames, usb_frames;
    uint32_t used, seq, received, limit, bulk_seq;
    bool control, bulk_out, bulk_in;
    uint32_t regs[MiB / 4];
    uint8_t bytes[256];
    unsigned count, head;
};

/* TC0/TC1 channels, compare RC interrupt in UP_RC mode. */
static unsigned tc_offset(unsigned n)
{
    return (n < 3 ? 0xc000 : 0x10000) + (n % 3) * 0x40;
}

static void tc_update(Channel *ch)
{
    Companion *s = ch->s;
    unsigned base = tc_offset(ch->n);
    qemu_set_irq(qdev_get_gpio_in(DEVICE(&s->arm), 23 + ch->n),
                 !!(REG(s, base + 0x20) & REG(s, base + 0x2c) & 0x10));
}

static uint32_t tc_clock(Companion *s, unsigned base)
{
    static const unsigned clocks[] = { 150000000, 18750000, 4687500, 1171875, 32768, 0, 0, 0 };
    return clocks[REG(s, base + 4) & 7];
}

static void tc_reload(Channel *ch)
{
    Companion *s = ch->s;
    unsigned base = tc_offset(ch->n);
    unsigned hz = tc_clock(s, base);
    unsigned rc = REG(s, base + 0x1c);
    timer_del(ch->timer);
    if (hz && rc && REG(s, base + 0x20) & (1u << 16)) {
        uint64_t ns = muldiv64(rc, NANOSECONDS_PER_SECOND, hz);
        ch->start = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);
        timer_mod(ch->timer, ch->start + MAX(1000, ns));
    }
}

static void tc_fire(void *opaque)
{
    Channel *ch = opaque;
    REG(ch->s, tc_offset(ch->n) + 0x20) |= 0x10;
    tc_reload(ch);
    tc_update(ch);
}

static Channel *tc_lookup(Companion *s, unsigned addr)
{
    if (addr >= 0xc000 && addr < 0xc0c0) {
        return s->tc + (addr - 0xc000) / 0x40;
    }
    if (addr >= 0x10000 && addr < 0x100c0) {
        return s->tc + 3 + (addr - 0x10000) / 0x40;
    }
    return NULL;
}

static void tc_store(Channel *ch, unsigned reg, uint32_t value)
{
    Companion *s = ch->s;
    unsigned base = tc_offset(ch->n);
    switch (reg) {
    case 0:
        if (value & 2) {
            REG(s, base + 0x20) &= ~(1u << 16);
        } else if (value & 1) {
            REG(s, base + 0x20) |= 1u << 16;
        }
        tc_reload(ch);
        break;
    case 0x1c:
        tc_reload(ch);
        break;
    case 0x24:
        REG(s, base + 0x2c) |= value;
        break;
    case 0x28:
        REG(s, base + 0x2c) &= ~value;
        break;
    }
    tc_update(ch);
}

/* Only XDMAC channel 0, UART0 transmit from the guest SRAM. */
static void dma_update(Companion *s)
{
    uint32_t status = (REG(s, DMA + 0x58) & REG(s, DMA + 0x5c)) ? 1 : 0;
    REG(s, DMA + 0x18) = status;
    qemu_set_irq(qdev_get_gpio_in(DEVICE(&s->arm), 58), !!(status & REG(s, DMA + 0x14)));
}

static void dma_done(void *opaque)
{
    Companion *s = opaque;
    uint32_t src = REG(s, DMA + 0x60) - 0x20400000u;
    uint32_t dst = REG(s, DMA + 0x64);
    uint32_t len = REG(s, DMA + 0x70) & 0xffffff;
    if (dst == 0x40000000 + UART + 0x1c && len && len <= 4096 &&
        src <= 384 * KiB - len &&
        qemu_chr_fe_write(&s->serial, s->sram + src, len) == len) {
        REG(s, DMA + 0x60) += len;
        REG(s, DMA + 0x70) = 0;
        REG(s, DMA + 0x5c) |= 1;
    } else {
        REG(s, DMA + 0x5c) |= 0x10;
    }
    REG(s, DMA + 0x24) &= ~1u;
    dma_update(s);
}

static void dma_store(Companion *s, unsigned offset, uint32_t value)
{
    switch (offset) {
    case 0x0c:
        REG(s, DMA + 0x14) |= value;
        break;
    case 0x10:
        REG(s, DMA + 0x14) &= ~value;
        break;
    case 0x50:
        REG(s, DMA + 0x58) |= value;
        break;
    case 0x54:
        REG(s, DMA + 0x58) &= ~value;
        break;
    case 0x1c:
        if (value & 1) {
            uint32_t len = REG(s, DMA + 0x70) & 0xffffff;
            uint32_t div = REG(s, UART + 0x20) & 0xffff;
            int64_t ns = muldiv64((uint64_t)MIN(len, 4096) * div * 160,
                                  NANOSECONDS_PER_SECOND, 150000000);
            REG(s, DMA + 0x24) |= 1;
            timer_mod(s->tx, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + MAX(ns, 1000));
        }
        break;
    case 0x20:
        if (value & 1) {
            timer_del(s->tx);
            REG(s, DMA + 0x24) &= ~1u;
        }
        break;
    }
    dma_update(s);
}

static void uart_update(Companion *s)
{
    uint32_t status = (s->count ? 1u : 0u) | 0x202u;
    REG(s, UART + 0x14) = status;
    qemu_set_irq(qdev_get_gpio_in(DEVICE(&s->arm), 7), !!(status & REG(s, UART + 0x10)));
}

static int uart_can_read(void *opaque)
{
    Companion *s = opaque;
    return sizeof(s->bytes) - s->count;
}

static void uart_receive(void *opaque, const uint8_t *buf, int size)
{
    Companion *s = opaque;
    for (int i = 0; i < size && s->count < sizeof(s->bytes); i++) {
        s->bytes[(s->head + s->count++) % sizeof(s->bytes)] = buf[i];
    }
    uart_update(s);
}

#define USB(s, off) REG(s, USBHS + (off))
#define EP(s, n, off) USB(s, (off) + 4*(n))
#define IRQ_RESET 8u
#define EP_TX 1u
#define EP_OUT 2u
#define EP_SETUP 4u
#define EP_CFG 0x40000u
#define EP_FIFO (1u << 14)
#define EP_RWALL (1u << 16)
#define EP_BUSY (1u << 12)
#define EP_COUNT (0x7ffu << 20)

static void usb_update(Companion *s)
{
    uint32_t status = USB(s, 4) & 0xfff;
    for (unsigned ep = 0; ep < 10; ep++) {
        if (EP(s, ep, 0x130) & EP(s, ep, 0x1c0) & 0xff) {
            status |= 1u << (ep + 12);
        }
    }
    for (unsigned ep = 1; ep <= 2; ep++) {
        unsigned offset = 0x300 + 16 * ep;
        if (USB(s, offset + 8) & USB(s, offset + 12) & 0x70) {
            status |= 1u << (ep + 24);
        }
    }
    USB(s, 4) = status;
    qemu_set_irq(qdev_get_gpio_in(DEVICE(&s->arm), 34), !!(status & USB(s, 0x10)));
}

static void usb_send(Companion *s, uint8_t op, unsigned ep, unsigned length)
{
    MmiPacket reply = { .op = op, .ep = ep, .seq = s->seq, .length = length };
    if (length > sizeof(reply.data) || ep >= 10) {
        return;
    }
    if (ep == 1) {
        reply.seq = s->bulk_seq;
    }
    memcpy(reply.data, s->banks[ep], length);
    if (qemu_chr_fe_backend_connected(&s->usb)) {
        qemu_chr_fe_write(&s->usb, (uint8_t *)&reply, sizeof(reply));
    }
}

/* USBHS DMA channels 1 and 2, one guest SRAM buffer, no descriptors. */
static void usb_dma(Companion *s, unsigned ep)
{
    unsigned dma = 0x300 + ep * 16;
    uint32_t ctrl = USB(s, dma + 8);
    uint32_t status = USB(s, dma + 12);
    uint32_t off = USB(s, dma + 4) - 0x20400000u;
    if (!(status & 1) || (ctrl & 2) ||
        (ep == 1 && !s->bulk_out) || (ep == 2 && s->bulk_in)) {
        return;
    }
    unsigned remaining = status >> 16;
    if (!remaining) {
        remaining = 65536;
    }
    unsigned n = ep == 1 ? (EP(s, 1, 0x130) & EP_COUNT) >> 20 :
                           MIN(remaining, 512u);
    if (n > 512 || n > remaining || off > 384 * KiB - n) {
        return;
    }
    if (ep == 1) {
        memcpy(s->sram + off, s->banks[ep], n);
        s->bulk_out = false;
        EP(s, 1, 0x130) = 0;
        EP(s, 1, 0x1c0) &= ~EP_FIFO;
        usb_send(s, MMI_DONE, 1, 0);
    } else {
        memcpy(s->banks[ep], s->sram + off, n);
        s->bulk_in = true;
        EP(s, 2, 0x130) = EP_BUSY;
        EP(s, 2, 0x1c0) &= ~EP_FIFO;
        usb_send(s, MMI_IN, 2, n);
    }
    USB(s, dma + 4) += n;
    remaining -= n;
    uint32_t flags = n < 512 && ep == 1 && (ctrl & 4) ? 16u : 0;
    flags |= remaining ? 0 : 32;
    if (flags) {
        USB(s, dma + 8) &= ~1u;
    }
    USB(s, dma + 12) = (remaining << 16) | (flags ? flags : 3);
    if (ep == 1 && ++s->usb_frames <= 128) {
        fprintf(stderr, "SAM USB OUT %u\n", n);
    }
}

static void usb_message(Companion *s, const MmiPacket *p)
{
    unsigned ep = p->ep;
    unsigned n = p->length;
    if (ep >= 10 || n > sizeof(p->data)) {
        return;
    }
    switch (p->op) {
    case MMI_RESET:
        s->seq = p->seq;
        s->control = s->bulk_out = s->bulk_in = false;
        s->pushed[2] = 0;
        EP(s, 1, 0x130) = EP(s, 2, 0x130) = 0;
        EP(s, 1, 0x1c0) = EP(s, 2, 0x1c0) = 0;
        USB(s, 0) &= ~0xffu;
        USB(s, 4) |= IRQ_RESET;
        break;
    case MMI_SETUP:
        if (!ep && n == 8) {
            s->seq = p->seq;
            s->control = true;
            s->limit = p->data[6] | (p->data[7] << 8);
            s->received = 0;
            s->pushed[0] = 0;
            memcpy(s->banks[0], p->data, n);
            USB(s, 0x130) = EP_SETUP | (n << 20);
        }
        break;
    case MMI_OUT:
        if (ep == 1 && !s->bulk_out && (EP(s, 1, 0x100) & 2)) {
            s->bulk_seq = p->seq;
            memcpy(s->banks[1], p->data, n);
            s->bulk_out = true;
            EP(s, 1, 0x130) = EP_OUT | EP_BUSY | (n << 20) | (n ? EP_RWALL : 0);
            EP(s, 1, 0x1c0) |= EP_FIFO;
            usb_dma(s, 1);
        }
        break;
    case MMI_DONE:
        if (ep == 2 && s->bulk_in) {
            s->bulk_in = false;
            EP(s, 2, 0x130) = EP_TX | EP_RWALL;
            EP(s, 2, 0x1c0) |= EP_FIFO;
            usb_dma(s, 2);
        }
        break;
    }
    usb_update(s);
}

static int usb_can_read(void *opaque)
{
    Companion *s = opaque;
    return sizeof(s->packet) - s->used;
}

static void usb_receive(void *opaque, const uint8_t *buf, int size)
{
    Companion *s = opaque;
    if (size <= 0 || size > usb_can_read(s)) {
        return;
    }
    memcpy((uint8_t *)&s->packet + s->used, buf, size);
    s->used += size;
    if (s->used == sizeof(s->packet)) {
        s->used = 0;
        usb_message(s, &s->packet);
    }
}

static uint64_t fifo_read(void *opaque, hwaddr addr, unsigned size)
{
    Companion *s = opaque;
    unsigned ep = addr / 0x8000, pos = addr % 0x8000;
    uint64_t value = 0;
    if (ep < 10 && pos + size <= sizeof(s->banks[ep])) {
        memcpy(&value, &s->banks[ep][pos], size);
    }
    return value;
}

static void fifo_write(void *opaque, hwaddr addr, uint64_t data, unsigned size)
{
    Companion *s = opaque;
    unsigned ep = addr / 0x8000, pos = addr % 0x8000;
    if (ep < 10 && pos + size <= sizeof(s->banks[ep])) {
        memcpy(&s->banks[ep][pos], &data, size);
        s->pushed[ep] = MAX(s->pushed[ep], pos + size);
    }
}

static const MemoryRegionOps fifo_ops = {
    .read = fifo_read, .write = fifo_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 1, .max_access_size = 4 },
};

static void usb_commit(Companion *s, unsigned ep, uint32_t events)
{
    EP(s, ep, 0x130) &= ~events;
    if (events & (EP_SETUP | EP_OUT)) {
        EP(s, ep, 0x130) &= ~EP_COUNT;
    }
    if (!ep && (events & EP_SETUP)) {
        USB(s, 0x130) |= EP_TX;
    } else if (!ep && (events & EP_TX) && s->control) {
        unsigned n = s->pushed[0];
        usb_send(s, MMI_IN, 0, n);
        s->pushed[0] = 0;
        s->received += n;
        USB(s, 0x130) |= EP_TX;
        if (n < 64 || s->received >= s->limit) {
            s->control = false;
            if (s->limit) {
                USB(s, 0x130) |= EP_OUT;
            }
        }
    }
}

static void usb_store(Companion *s, unsigned offset, uint32_t value)
{
    uint32_t old = USB(s, offset);
    unsigned ep;
    if ((offset < 0x160 && offset != 8 && offset != 0x0c &&
         offset != 0x14 && offset != 0x18) || offset >= 0x248) {
        USB(s, offset) = value;
    }
    switch (offset) {
    case 0:
        if ((old & 0x100) && !(value & 0x100)) {
            usb_send(s, MMI_ATTACH, 0, 0);
        }
        break;
    case 8:
        USB(s, 4) &= ~value;
        break;
    case 0x0c:
        USB(s, 4) |= value;
        break;
    case 0x14:
        USB(s, 0x10) &= ~value;
        break;
    case 0x318:
    case 0x328:
        USB(s, offset + 4) = (value & 1) ? (value & 0xffff0000) | 3 : 0;
        usb_dma(s, (offset - 0x308) / 16);
        break;
    case 0x18:
        USB(s, 0x10) |= value;
        break;
    default:
        if (offset >= 0x100 && offset < 0x248) {
            ep = ((offset - 0x100) % 0x30) / 4;
            if (ep >= 10) {
                break;
            }
            switch (offset - 4 * ep) {
            case 0x100:
                if ((value & 2) && (value & 0x100)) {
                    EP(s, ep, 0x130) |= EP_TX | EP_RWALL;
                    EP(s, ep, 0x1c0) |= EP_FIFO;
                }
                break;
            case 0x160:
                usb_commit(s, ep, value);
                break;
            case 0x190:
                EP(s, ep, 0x130) |= value;
                break;
            case 0x1f0:
                EP(s, ep, 0x1c0) |= value;
                if ((value & 0x80000) && !ep && s->control) {
                    s->control = false;
                    usb_send(s, MMI_STALL, ep, 0);
                }
                break;
            case 0x220:
                EP(s, ep, 0x1c0) &= ~value;
                if ((value & EP_FIFO) && ep == 1 && s->bulk_out) {
                    s->bulk_out = false;
                    EP(s, 1, 0x130) = 0;
                    usb_send(s, MMI_DONE, 1, 0);
                } else if ((value & EP_FIFO) && ep == 2 && !s->bulk_in) {
                    s->bulk_in = true;
                    EP(s, 2, 0x130) = EP_BUSY;
                    usb_send(s, MMI_IN, 2, s->pushed[2]);
                    s->pushed[2] = 0;
                }
                break;
            }
        }
        break;
    }
    usb_update(s);
}

static void gmac_irq(Companion *s);

static uint64_t sam_read(void *opaque, hwaddr addr, unsigned size)
{
    Companion *s = opaque;
    Channel *ch = tc_lookup(s, addr);
    uint32_t value = REG(s, addr);
    if (ch && (addr & 63) == 0x20) {
        REG(s, addr) &= 0xffff0000;
        tc_update(ch);
    } else if (ch && (addr & 63) == 0x10) {
        unsigned base = tc_offset(ch->n);
        if (REG(s, base + 0x20) & (1u << 16)) {
            value = muldiv64(qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) - ch->start,
                             tc_clock(s, base), NANOSECONDS_PER_SECOND);
        }
    }
    switch (addr) {
    case DMA + 0x5c:
        REG(s, addr) = 0;
        dma_update(s);
        break;
    case 0xe0a14:
        value = 0x202;
        break;
    case UART + 0x18:
        if (s->count) {
            value = s->bytes[s->head];
            s->head = (s->head + 1) % sizeof(s->bytes);
            --s->count;
            uart_update(s);
            qemu_chr_fe_accept_input(&s->serial);
        }
        break;
    case 0xe1838: {
        uint32_t div = REG(s, 0xe1830) & 0xffff;
        value = muldiv64(qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL), 32768, NANOSECONDS_PER_SECOND) /
            (div ? div : 65536);
        break;
    }
    case PMC + 0x68:
        value = (1u << 24) | (1u << 17) | (1u << 3);
        if (REG(s, PMC + 0x20) & 1) value |= 1;
        if (REG(s, PMC + 0x20) & (1u << 24)) value |= 1u << 16;
        if (REG(s, PMC + 0x28) & 0x7ff0000) value |= 1u << 1;
        if (REG(s, PMC + 0x1c) & (1u << 16)) value |= 1u << 6;
        value |= REG(s, PMC + 0x08) & 0x7f00;
        break;
    case PMC + 0x24:
        value = (1u << 16) | 5859;
        break;
    case 0xe0c08:
        value = !s->info.enabled;
        break;
    case GMAC + 0x24:
        REG(s, addr) = 0;
        gmac_irq(s);
        break;
    case GMAC + 8:
        value = 4;
        break;
    case USBHS + 0x31c:
    case USBHS + 0x32c:
        REG(s, addr) &= ~0x70u;
        usb_update(s);
        break;
    case USBHS + 0x804:
        value = 0x1400 | ((REG(s, USBHS + 0x800) & 0xc000) == 0x8000 ? 1u << 14 : 0);
        break;
    }
    if (addr >= USBHS + 0x130 && addr < USBHS + 0x158 && (REG(s, addr - 0x30) & 2)) {
        value |= EP_CFG;
    }
    return value;
}

/* IEEE 802.3 Clause 22, isolated 100BASE-T1 link to a local sink.
 * Address zero is the only populated PHY. No packet reaches a host NIC. */
static void phy_reset(Companion *s)
{
    memset(s->phy, 0, sizeof(s->phy));
    s->phy[MII_BMCR] = 0x2100;
    s->phy[MII_BMSR] = 0x0041;
    s->phy[MII_PHYID1] = 0x2000;
    s->phy[MII_PHYID2] = 0xa253;
}

static uint32_t mdio(Companion *s, uint32_t man)
{
    unsigned phy = (man >> 23) & 31;
    unsigned reg = (man >> 18) & 31;
    unsigned op = (man >> 28) & 3;
    uint16_t data = 0xffff;
    if ((man & (1u << 30)) && !phy) {
        if (op == 1) {
            if (reg == MII_BMCR && (man & MII_BMCR_RESET)) {
                phy_reset(s);
            } else if (reg == MII_BMCR) {
                s->phy[reg] = (uint16_t)man & ~MII_BMCR_ANRESTART;
            } else if (reg == 14 && (s->phy[13] & 31) == 31) {
                if (!(s->phy[13] >> 14)) {
                    s->reg_addr = man;
                } else if (s->reg_addr < ARRAY_SIZE(s->mdio_regs)) {
                    s->mdio_regs[s->reg_addr] = man;
                }
            } else if (reg > 6) {
                s->phy[reg] = man;
            }
        }
        data = s->phy[reg];
        if (reg == 14 && (s->phy[13] & 31) == 31 && (s->phy[13] >> 14) &&
            s->reg_addr < ARRAY_SIZE(s->mdio_regs)) {
            data = s->mdio_regs[s->reg_addr];
        }
        if (!(s->phy[MII_BMCR] & (MII_BMCR_ISOLATE | MII_BMCR_PDOWN))) {
            if (reg == MII_BMSR) {
                data |= 0x24;
            } else if (reg == 16) {
                data = 0x15;
            }
        }
    }
    return op == 2 ? (man & 0xffff0000) | data : man;
}

/* TX descriptor ring for the isolated MAC. The far end is a sink,
 * independent of the host's network. No RX packets are synthesized. */
static void gmac_irq(Companion *s)
{
    uint32_t pending = REG(s, GMAC + 0x24) & ~REG(s, GMAC + 0x30);
    qemu_set_irq(qdev_get_gpio_in(DEVICE(&s->arm), 39), pending != 0);
}

static void gmac_tx(Companion *s)
{
    uint32_t start = REG(s, GMAC + 0x1c) - 0x20400000u;
    uint32_t index = s->tx_index;
    uint32_t first = index;
    unsigned bytes = 0;
    for (unsigned i = 0; i < 128; i++) {
        if (start > 384 * KiB - 8 || index > (384 * KiB - start - 8) / 8) {
            break;
        }
        uint8_t *d = s->sram + start + index * 8;
        uint32_t flags = ldl_le_p(d + 4);
        uint32_t src = ldl_le_p(d) - 0x20400000u;
        uint32_t n = flags & 0x3fff;
        if ((flags & (1u << 31)) || !n || src > 384 * KiB - n) {
            break;
        }
        bytes += n;
        index = (flags & (1u << 30)) ? 0 : index + 1;
        if (flags & (1u << 15)) {
            uint8_t *status = s->sram + start + first * 8 + 4;
            stl_le_p(status, ldl_le_p(status) | 0x80000000u);
            first = index;
            s->tx_index = index;
            REG(s, GMAC + 0x14) |= 1u << 5;
            REG(s, GMAC + 0x24) |= 1u << 7;
            REG(s, GMAC + 0x100) += bytes;
            REG(s, GMAC + 0x108)++;
            if (++s->sent_frames <= 128) {
                fprintf(stderr, "SAM GMAC TX %u\n", bytes);
            }
            bytes = 0;
        } else if (index == first) {
            break;
        }
    }
    gmac_irq(s);
}

static void gmac_write(Companion *s, unsigned addr, uint32_t value)
{
    switch (addr - GMAC) {
    case 0:
        REG(s, addr) = value & ~0x720u;
        if (!(value & 8)) {
            s->tx_index = 0;
        }
        if ((value & 0x208) == 0x208) {
            gmac_tx(s);
        }
        return;
    case 0x14:
    case 0x20:
        REG(s, addr) &= ~value;
        return;
    case 0x1c:
        REG(s, addr) = value & ~3u;
        s->tx_index = 0;
        return;
    case 0x28:
        REG(s, GMAC + 0x30) &= ~value;
        gmac_irq(s);
        return;
    case 0x2c:
        REG(s, GMAC + 0x30) |= value;
        gmac_irq(s);
        return;
    case 0x34:
        REG(s, addr) = mdio(s, value);
        return;
    default:
        REG(s, addr) = value;
    }
}

static void sam_write(void *opaque, hwaddr addr, uint64_t value, unsigned size)
{
    Companion *s = opaque;
    if (addr >= USBHS && addr < USBHS + 0x810) {
        usb_store(s, addr - USBHS, value);
        return;
    }
    if (addr >= GMAC && addr <= GMAC + 0x34) {
        gmac_write(s, addr, value);
        return;
    }
    REG(s, addr) = value;
    Channel *ch = tc_lookup(s, addr);
    if (ch) {
        tc_store(ch, addr & 63, value);
        return;
    }
    if (addr >= DMA && addr < DMA + 0x90) {
        dma_store(s, addr - DMA, value);
        return;
    }
    switch (addr) {
    case UART + 0x1c: {
        uint8_t byte = value;
        qemu_chr_fe_write(&s->serial, &byte, 1);
        break;
    }
    case UART + 8:
        REG(s, UART + 0x10) |= value;
        uart_update(s);
        break;
    case UART + 12:
        REG(s, UART + 0x10) &= ~value;
        uart_update(s);
        break;
    case 0xe0c04:
        switch (value & 0xff) {
        case 0x0e:
        case 0x14:
            memory_region_set_enabled(&s->info, true);
            break;
        case 0x0f:
        case 0x15:
            memory_region_set_enabled(&s->info, false);
            break;
        }
        break;
    case 0xe1810:
        if (value & 8) REG(s, 0xe1824) |= 128;
        break;
    case PMC:
    case PMC + 0x10:
    case PMC + 0x100:
        REG(s, addr + 8) |= value;
        break;
    case PMC + 4:
    case PMC + 0x14:
    case PMC + 0x104:
        REG(s, addr + 4) &= ~value;
        break;
    }
}

static const MemoryRegionOps sam_ops = {
    .read = sam_read, .write = sam_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 1, .max_access_size = 4 },
};

static void sam_init(MachineState *m)
{
    Companion *s = g_new0(Companion, 1);
    MemoryRegion *memory = get_system_memory();
    Clock *cpu = clock_new(OBJECT(m), "cpuclk");
    Clock *ref = clock_new(OBJECT(m), "refclk");
    DeviceState *arm;
    if (m->ram_size != 384 * KiB || !serial_hd(0) || !serial_hd(1)) {
        error_report("SAMV71 requires 384 KiB SRAM and private UART and USB links");
        exit(1);
    }
    clock_set_hz(cpu, 300000000);
    clock_set_hz(ref, 32768);
    memory_region_init_rom(&s->flash, NULL, "samv71.flash", 2 * MiB, &error_fatal);
    memory_region_init_alias(&s->alias, OBJECT(m), "samv71.alias", &s->flash, 0, 2 * MiB);
    memory_region_add_subregion(memory, 0, &s->alias);
    memory_region_add_subregion(memory, 0x400000, &s->flash);
    /* This disposable board has a blank factory information bank. */
    memory_region_init_rom(&s->info, NULL, "samv71.info", 512, &error_fatal);
    memset(memory_region_get_ram_ptr(&s->info), 0xff, 512);
    memory_region_set_enabled(&s->info, false);
    memory_region_add_subregion_overlap(memory, 0x400000, &s->info, 1);
    memory_region_add_subregion(memory, 0x20400000, m->ram);
    memory_region_init_io(&s->io, OBJECT(m), &sam_ops, s, "samv71.io", MiB);
    memory_region_add_subregion(memory, 0x40000000, &s->io);
    memory_region_init_io(&s->fifo, OBJECT(m), &fifo_ops, s, "samv71.fifo", 0x50000);
    memory_region_add_subregion(memory, 0xa0100000, &s->fifo);
    object_initialize_child(OBJECT(m), "armv7m", &s->arm, TYPE_ARMV7M);
    arm = DEVICE(&s->arm);
    qdev_prop_set_uint32(arm, "num-irq", 80);
    qdev_prop_set_uint32(arm, "mpu-ns-regions", 16);
    qdev_prop_set_string(arm, "cpu-type", m->cpu_type);
    qdev_connect_clock_in(arm, "cpuclk", cpu);
    qdev_connect_clock_in(arm, "refclk", ref);
    object_property_set_link(OBJECT(arm), "memory", OBJECT(memory), &error_abort);
    sysbus_realize(SYS_BUS_DEVICE(arm), &error_fatal);
    s->sram = memory_region_get_ram_ptr(m->ram);
    s->tx = timer_new_ns(QEMU_CLOCK_VIRTUAL, dma_done, s);
    REG(s, DMA) = 23;
    for (unsigned i = 0; i < ARRAY_SIZE(s->tc); i++) {
        Channel *ch = &s->tc[i];
        ch->s = s;
        ch->n = i;
        ch->timer = timer_new_ns(QEMU_CLOCK_VIRTUAL, tc_fire, ch);
    }
    /* ATSAMV71Q21B silicon revision, not a per-device identifier. */
    REG(s, 0xe0940) = 0xa1220e01;
    REG(s, 0xe0944) = 2;
    REG(s, PMC + 0x20) = 8;
    REG(s, PMC + 0x30) = 1;
    REG(s, 0xe1818) = 0x5a00;
    REG(s, 0xe1854) = 0x3fff2fff;
    phy_reset(s);
    REG(s, GMAC + 0x30) = UINT32_MAX;
    REG(s, USBHS) = 0x100;
    REG(s, USBHS + 0x800) = 0x03004000;
    qemu_chr_fe_init(&s->usb, serial_hd(1), &error_fatal);
    qemu_chr_fe_set_handlers(&s->usb, usb_can_read, usb_receive, NULL, NULL, s, NULL, true);
    qemu_chr_fe_init(&s->serial, serial_hd(0), &error_fatal);
    qemu_chr_fe_set_handlers(&s->serial, uart_can_read, uart_receive, NULL, NULL, s, NULL, true);
    uart_update(s);
    armv7m_load_kernel(s->arm.cpu, m->kernel_filename, 0x400000, 2 * MiB);
}

static void sam_class(MachineClass *mc)
{
    static const char * const cpus[] = { ARM_CPU_TYPE_NAME("cortex-m7"), NULL };
    mc->valid_cpu_types = cpus;
    mc->desc = "SAMV71 isolated peripheral lab";
    mc->init = sam_init;
    mc->max_cpus = 1;
    mc->default_ram_id = "samv71.ram";
    mc->default_ram_size = 384 * KiB;
}

DEFINE_MACHINE_ARM("samv71-lab", sam_class)
