/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Apollo Lake LPSS. Audio, display receiver and optional SPI bench. */
#include "qemu/osdep.h"
#include "qapi/error.h"
#include "qemu/module.h"
#include "qemu/timer.h"
#include "qemu/crc-ccitt.h"
#include "hw/pci/pci_device.h"
#include "hw/i2c/i2c.h"
#include "hw/i2c/designware_i2c.h"
#include "hw/core/irq.h"
#include "hw/core/sysbus.h"
#include "hw/intc/ioapic.h"
#include "hw/core/qdev-properties.h"
#include <zlib.h>

typedef struct {
    PCIDevice pci;
    DesignWareI2CState dw;
    MemoryRegion priv;
    uint32_t registers[64];
    qemu_irq irq;
    uint8_t audio_addr;
    bool direct_irq, ub940;
    uint32_t irq_us, lvds_lock_ms;
    qemu_irq pin;
    QEMUTimer *timer;
} LpssI2C;

typedef struct {
    I2CSlave slave;
    uint8_t bytes[256];
    uint8_t reg;
    bool select;
    uint32_t tx, rx, stops;
} AudioRegisters;

static int audio_event(I2CSlave *dev, enum i2c_event kind)
{
    AudioRegisters *s = (AudioRegisters *)dev;
    if (kind == I2C_FINISH && dev->address == 0x18 &&
        (++s->stops <= 8 || !(s->stops % 256))) {
        fprintf(stderr, "APL I2C2 audio stops=%u tx=%u rx=%u\n",
                s->stops, s->tx, s->rx);
    }
    s->select = (kind == I2C_START_SEND);
    return 0;
}

static int audio_write(I2CSlave *dev, uint8_t value)
{
    AudioRegisters *s = (AudioRegisters *)dev;
    s->tx++;
    if (s->select) {
        s->reg = value;
        s->select = false;
    } else {
        s->bytes[s->reg++] = value;
    }
    return 0;
}

static uint8_t audio_read(I2CSlave *dev)
{
    AudioRegisters *s = (AudioRegisters *)dev;
    s->rx++;
    return s->bytes[s->reg++];
}

static void audio_class(ObjectClass *oc, const void *data)
{
    I2CSlaveClass *c = I2C_SLAVE_CLASS(oc);
    c->event = audio_event;
    c->send = audio_write;
    c->recv = audio_read;
}

/* DS90UB940-Q1 subset used on LPSS I2C1. The input is an explicit
 * simulated FPD-Link carrier. GPIO lock is independent of CSI output. */
typedef struct {
    I2CSlave slave;
    uint8_t bytes[256], csi[256], gpio[2][3], reg;
    qemu_irq csi_output;
    bool select;
    uint32_t lock_ms, operations;
} DisplayReceiver;

static void receiver_update(DisplayReceiver *s)
{
    bool lock = s->lock_ms && qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL) >= s->lock_ms;
    qemu_set_irq(s->csi_output, lock && (s->bytes[2] & 0xc0) != 0x40);
}

static void receiver_init(Object *obj)
{
    DisplayReceiver *s = (DisplayReceiver *)obj;
    qdev_init_gpio_out_named(DEVICE(obj), &s->csi_output, "csi-enable", 1);
}

static void receiver_reset(DisplayReceiver *s)
{
    memset(s->bytes, 0, sizeof(s->bytes));
    memset(s->csi, 0, sizeof(s->csi));
    memset(s->gpio, 0, sizeof(s->gpio));
    s->bytes[0] = 0x68;
    s->bytes[1] = 4;
    s->bytes[2] = 0x80;
    s->bytes[0x34] = 1;
    s->csi[0x16] = 2;
    memcpy(s->bytes + 0xf0, "_UB940", 6);
    receiver_update(s);
}

static int receiver_event(I2CSlave *dev, enum i2c_event kind)
{
    DisplayReceiver *s = (DisplayReceiver *)dev;
    s->select = kind == I2C_START_SEND;
    return 0;
}

static void receiver_access(DisplayReceiver *s, bool write, uint8_t reg, uint8_t data)
{
    unsigned n = ++s->operations;
    if (n <= 48 || is_power_of_2(n) || (write && n <= 256)) {
        fprintf(stderr, "APL UB940 %c reg=%02x data=%02x index=%02x n=%u virtual_ms=%"
                PRId64 "\n", write ? 'W' : 'R', reg, data, s->bytes[0x6c], n,
                qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL));
    }
}

static int receiver_write(I2CSlave *dev, uint8_t data)
{
    DisplayReceiver *s = (DisplayReceiver *)dev;
    if (s->select) {
        s->reg = data;
        s->select = false;
        return 0;
    }
    uint8_t reg = s->reg++;
    receiver_access(s, true, reg, data);
    if (reg == 1) {
        if (data & 2) {
            receiver_reset(s);
        }
    } else if (reg == 0x6d) {
        uint8_t index = s->bytes[0x6c];
        s->csi[index] = index == 0x16 ? data & 6 : data;
    } else if (reg >= 0x1d && reg <= 0x1f) {
        for (unsigned port = 0; port < 2; ++port) {
            if (s->bytes[0x34] & (1u << port)) {
                s->gpio[port][reg - 0x1d] = data;
            }
        }
    } else if (reg == 2 || reg == 0x23 || reg == 0x34 || reg == 0x40 ||
               reg == 0x43 || reg == 0x6c) {
        s->bytes[reg] = data;
        if (reg == 2) {
            receiver_update(s);
        }
    }
    return 0;
}

static uint8_t receiver_read(I2CSlave *dev)
{
    DisplayReceiver *s = (DisplayReceiver *)dev;
    uint8_t reg = s->reg++, value = s->bytes[reg];
    bool carrier = s->lock_ms && qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL) >= s->lock_ms;
    receiver_update(s);
    if (reg == 0x6d) {
        uint8_t index = s->bytes[0x6c];
        value = s->csi[index];
        if (index == 0x16 && carrier && (s->bytes[2] & 0xc0) != 0x40) {
            value |= 1;
        }
    } else if (reg == 0x1c) {
        value = 0x20 | (unsigned)carrier;
    } else if (reg >= 0x1d && reg <= 0x1f) {
        value = s->gpio[!!(s->bytes[0x34] & 2)][reg - 0x1d];
    }
    receiver_access(s, false, reg, value);
    return value;
}

static void receiver_class(ObjectClass *oc, const void *data)
{
    I2CSlaveClass *c = I2C_SLAVE_CLASS(oc);
    c->event = receiver_event;
    c->send = receiver_write;
    c->recv = receiver_read;
}

static uint64_t priv_read(void *opaque, hwaddr offset, unsigned size)
{
    LpssI2C *s = opaque;
    return s->registers[offset >> 2];
}

static void priv_write(void *opaque, hwaddr offset, uint64_t value,
                       unsigned size)
{
    LpssI2C *s = opaque;
    if (offset < 0xfc) {
        s->registers[offset >> 2] = value;
    }
}

static const MemoryRegionOps priv_ops = {
    .read = priv_read, .write = priv_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 1, .max_access_size = 4 },
};

/*
 * Optional bench adapter. Avoid a synchronous level retrigger on every
 * EOI while the task that drains the interrupt has not yet been scheduled.
 * Sample only a pending DW interrupt and retry if IOAPIC masked the pulse.
 * This is a timing experiment, not a measured LPSS interrupt waveform.
 */
static void i2c_irq_sample(void *opaque)
{
    LpssI2C *s = opaque;

    timer_mod(s->timer, qemu_clock_get_us(QEMU_CLOCK_VIRTUAL) + s->irq_us);
    qemu_irq_pulse(s->pin);
}

static void i2c_irq_level(void *opaque, int pin, int level)
{
    LpssI2C *s = opaque;

    if (!level) {
        timer_del(s->timer);
    } else if (!timer_pending(s->timer)) {
        timer_mod(s->timer, qemu_clock_get_us(QEMU_CLOCK_VIRTUAL) + s->irq_us);
    }
}

static void i2c_realize(PCIDevice *pci, Error **errp)
{
    LpssI2C *s = (LpssI2C *)pci;
    if (pci_get_word(pci->config + PCI_DEVICE_ID) == 0x5ab0 &&
        s->audio_addr != 0x18 && s->audio_addr != 0x30) {
        error_setg(errp, "Expected 7-bit audio target 0x18 or 0x30");
        return;
    }
    if (s->irq_us && !s->direct_irq) {
        error_setg(errp, "I2C IRQ sampling requires a direct GSI");
        return;
    }
    object_initialize_child(OBJECT(s), "dw", &s->dw, TYPE_DESIGNWARE_I2C);
    if (!sysbus_realize(SYS_BUS_DEVICE(&s->dw), errp)) {
        return;
    }
    pci->config[PCI_INTERRUPT_PIN] = 1 + PCI_FUNC(pci->devfn);
    if (s->direct_irq) {
        /* Q35 PIRQ E-H rotation for slot 0x16. Avoid duplicating an
         * interrupt on legacy IRQ 10 or 11 alongside its native GSI. */
        unsigned fn = (pci_get_word(pci->config + PCI_DEVICE_ID) - 0x5aac) / 2;
        unsigned line = 20 + (0x16 + fn) % 4;
        Object *io = object_resolve_path_type("", TYPE_IOAPIC, NULL);
        if (!io || fn > 2 || pci->devfn != PCI_DEVFN(0x16, fn)) {
            error_setg(errp, "I2C direct routing requires IOAPIC and PCI 16.%u", fn);
            return;
        }
        pci->config[PCI_INTERRUPT_LINE] = line;
        pci->wmask[PCI_INTERRUPT_LINE] = 0;
        s->pin = qdev_get_gpio_in(DEVICE(io), line);
        if (s->irq_us) {
            s->timer = timer_new_us(QEMU_CLOCK_VIRTUAL, i2c_irq_sample, s);
            s->irq = qemu_allocate_irq(i2c_irq_level, s, 0);
        } else {
            s->irq = s->pin;
        }
    } else {
        s->irq = pci_allocate_irq(pci);
    }
    sysbus_connect_irq(SYS_BUS_DEVICE(&s->dw), 0, s->irq);
    s->registers[1] = 7;
    s->registers[63] = 0x100;
    memory_region_init_io(&s->priv, OBJECT(s), &priv_ops, s, "lpss-i2c", 256);
    memory_region_add_subregion(&s->dw.iomem, 0x200, &s->priv);
    pci_register_bar(pci, 0, PCI_BASE_ADDRESS_SPACE_MEMORY |
                     PCI_BASE_ADDRESS_MEM_TYPE_64, &s->dw.iomem);
    if (s->ub940) {
        DisplayReceiver *rx = (DisplayReceiver *)i2c_slave_create_simple(
            s->dw.bus, "apollo-ub940", 0x34);
        rx->lock_ms = s->lvds_lock_ms;
        receiver_reset(rx);
    }
    if (pci_get_word(pci->config + PCI_DEVICE_ID) == 0x5ab0) {
        /* IC_TAR holds the unshifted address. Keep a single responder. */
        i2c_slave_create_simple(s->dw.bus, "apollo-audio", s->audio_addr);
        if (s->audio_addr == 0x18) {
            fprintf(stderr, "APL I2C2 audio addr=0x18 register model\n");
        }
    }
}

static void lpss_exit(PCIDevice *pci)
{
    LpssI2C *s = (LpssI2C *)pci;
    if (s->timer) {
        timer_free(s->timer);
        qemu_free_irq(s->irq);
    } else if (s->direct_irq) {
        qemu_set_irq(s->irq, 0);
    } else {
        qemu_free_irq(s->irq);
    }
}

static const Property lpss_audio_props[] = {
    DEFINE_PROP_BOOL("x-audio-gsi20", LpssI2C, direct_irq, false),
    DEFINE_PROP_UINT32("x-audio-irq-us", LpssI2C, irq_us, 0),
    DEFINE_PROP_UINT8("x-audio-addr", LpssI2C, audio_addr, 0x30),
};

static const Property lpss_receiver_props[] = {
    DEFINE_PROP_BOOL("x-ub940", LpssI2C, ub940, false),
    DEFINE_PROP_BOOL("x-lvds-gsi23", LpssI2C, direct_irq, false),
    DEFINE_PROP_UINT32("x-lvds-irq-us", LpssI2C, irq_us, 0),
    DEFINE_PROP_UINT32("x-lvds-lock-ms", LpssI2C, lvds_lock_ms, 0),
};

static const Property lpss_analog_props[] = {
    DEFINE_PROP_BOOL("x-analog-gsi22", LpssI2C, direct_irq, false),
    DEFINE_PROP_UINT32("x-analog-irq-us", LpssI2C, irq_us, 0),
};

static void lpss_init(ObjectClass *oc, const void *variant)
{
    PCIDeviceClass *pc = PCI_DEVICE_CLASS(oc);
    if ((uintptr_t)variant == 0x5ab0) {
        device_class_set_props(DEVICE_CLASS(oc), lpss_audio_props);
    } else if ((uintptr_t)variant == 0x5aae) {
        device_class_set_props(DEVICE_CLASS(oc), lpss_receiver_props);
    } else if ((uintptr_t)variant == 0x5aac) {
        device_class_set_props(DEVICE_CLASS(oc), lpss_analog_props);
    }
    pc->realize = i2c_realize;
    pc->exit = lpss_exit;
    pc->class_id = 0x1180;
    pc->vendor_id = PCI_VENDOR_ID_INTEL;
    pc->device_id = (uintptr_t)variant;
}

#define APL_I2C(n) { .name = "apollo-i2c" #n, .parent = TYPE_PCI_DEVICE, \
    .instance_size = sizeof(LpssI2C), .class_init = lpss_init, \
    .class_data = (void *)(0x5aac + 2 * (n)), \
    .interfaces = (const InterfaceInfo[]) {{ INTERFACE_CONVENTIONAL_PCI_DEVICE }, { }} }

/* SW0088 lab peer. Without x-kss-bench the MISO line stays idle-high.
 * Optional signals are emitted only after the guest's APP_RUN reply. */
enum KssStep { KSS_OFF, KSS_IDLE, KSS_READY, KSS_RESTORE, KSS_COMM, KSS_RUN,
               KSS_DATA, KSS_INSTRUMENTS, KSS_AUDIO, KSS_AUDIO_REPLY };
enum AudioNode { AUDIO_OFF, AUDIO_INSTALLED, AUDIO_ADVERTISED, AUDIO_CONFIGURED,
                 AUDIO_CATALOG };
static const char *const kss_profiles[] = {
    "off", "idle", "ready", "restore", "comm", "run"
};
typedef struct {
    char *profile;
    enum KssStep limit, next, sending, awaiting;
    uint8_t mosi[128], miso[128], sequence;
    unsigned position, accepted, rejected, acknowledged, duplicates;
    bool started, seen;
    uint8_t last_seq, ignition;
    uint16_t speed_kmh, tach_rpm;
    uint32_t step_ms, hold_ms;
    uint32_t command, confirmed;
    int64_t run_ms, sample_ms, due_ms;
    bool running, retry, high, vehicle_input;
    bool clock_rome, italian, classic, mfl, base_coding, bap_audio;
    bool pulse_sent, key_down;
    uint8_t pulse, key, equipment;
    int64_t display_due_ms, coding_due_ms;
    int64_t audio_due_ms;
    uint8_t audio_node;
    bool audio_presence, audio_config_pending;
    uint16_t audio_pending;
    uint8_t audio_fct, audio_offset, audio_chunk;
    int64_t heartbeat_due_ms;
    unsigned audio_tx;
    GTimeZone *zone;
} KssPeer;

/* Complete channel-0 L4C record. The final status byte belongs to the
 * application payload and is covered by the inner CCITT checksum. */
static unsigned l4c(uint8_t *b, uint16_t id, const uint8_t *data, unsigned size)
{
    stw_be_p(b, 0xbabe);
    stw_be_p(b + 2, size << 2);
    stw_be_p(b + 4, id << 4);
    stw_be_p(b + 6, crc_ccitt_false(0xffff, data, size));
    memcpy(b + 8, data, size);
    return 8 + size;
}

static bool display_key(uint8_t key)
{
    return (key >= 2 && key <= 5) || key == 7 || key == 0x23;
}

static unsigned display_clock(uint8_t *b, GDateTime *time)
{
    uint8_t data[10] = {0};
    stw_be_p(data, g_date_time_get_year(time));
    data[2] = g_date_time_get_second(time);
    data[3] = g_date_time_get_minute(time);
    data[4] = g_date_time_get_hour(time);
    data[5] = g_date_time_get_day_of_month(time);
    data[6] = g_date_time_get_month(time);
    data[7] = !!g_date_time_is_daylight_savings(time);
    data[8] = g_date_time_get_day_of_week(time); /* ISO 1..7, recalculated by the HMI. */
    return l4c(b, 0x3d, data, sizeof(data));
}

static unsigned display_settings(KssPeer *p, uint8_t *b)
{
    unsigned size = 0;
    if (p->zone) {
        GDateTime *time = g_date_time_new_now(p->zone);
        if (time) {
            size += display_clock(b + size, time);
            g_date_time_unref(time);
        }
    }
    if (p->italian) {
        const uint8_t language[] = {4, 0};
        size += l4c(b + size, 0x42, language, sizeof(language));
    }
    if (p->classic) {
        /* Selected, active, UI available, actual design, status. */
        const uint8_t design[] = {0, 0, 1, 0, 0};
        size += l4c(b + size, 0x52, design, sizeof(design));
    }
    if (p->equipment != UINT8_MAX) {
        /* ConfigM_Driverassist_Media on SW0088, 19 uint8 fields + status.
         * Explicitly absent equipment is distinct from an absent record. */
        uint8_t media[20] = {0};
        media[5] = !!(p->equipment & 1);  /* Audio */
        media[14] = !!(p->equipment & 2); /* Navigation_Kompass */
        media[15] = !!(p->equipment & 4); /* Telefon */
        size += l4c(b + size, 0x40, media, sizeof(media));
    }
    return size;
}

static void kss_vehicle_input(KssPeer *p)
{
    uint8_t bytes[10];
    int fd = open("vehicle.bin", O_RDONLY | O_NONBLOCK | O_NOFOLLOW);
    if (fd < 0) {
        return;
    }
    ssize_t size = read(fd, bytes, sizeof(bytes));
    close(fd);
    if (size != 8 && !(size == 9 && p->mfl && display_key(bytes[8]))) {
        return;
    }
    uint32_t command = ldl_le_p(bytes);
    uint16_t speed = lduw_le_p(bytes + 4), rpm = lduw_le_p(bytes + 6);
    if (command > p->command && speed <= 300 && rpm <= 8000) {
        p->speed_kmh = speed;
        p->tach_rpm = rpm;
        p->command = command;
        p->key = size == 9 ? bytes[8] : 0;
    }
}

static void kss_instruments(KssPeer *p, int64_t now)
{
    uint8_t *b = p->miso;
    unsigned size = 0;
    p->sample_ms = now - p->run_ms;
    bool send_audio = p->bap_audio && p->audio_node != AUDIO_CATALOG &&
                      p->sample_ms >= p->display_due_ms;
    if (p->key_down) {
        /* A release always precedes the next command. Retransmissions use miso. */
        p->key = 0;
    } else if (p->vehicle_input) {
        kss_vehicle_input(p);
    } else if (p->pulse && !p->pulse_sent && p->sample_ms >= p->step_ms) {
        p->key = p->pulse;
        p->pulse_sent = true;
    }
    p->high = p->vehicle_input ||
              (p->sample_ms >= p->step_ms && p->sample_ms - p->step_ms < p->hold_ms);
    if (p->speed_kmh != UINT16_MAX) {
        uint8_t speed[3] = {0};
        stw_be_p(speed, p->high ? p->speed_kmh * 100 : 0);
        size += l4c(b + 7 + size, 0xf0, speed, sizeof(speed));
    }
    if (p->tach_rpm != UINT16_MAX) {
        uint8_t tach[5] = {0};
        stw_be_p(tach, p->high ? p->tach_rpm : 0);
        stw_be_p(tach + 2, 2);
        size += l4c(b + 7 + size, 0xf6, tach, sizeof(tach));
    }
    if (p->sample_ms >= p->display_due_ms) {
        size += display_settings(p, b + 7 + size);
        p->display_due_ms = p->sample_ms + 1000;
    }
    if (p->mfl || p->pulse) {
        uint8_t wheel[8] = {p->key != 0, 0, 0, p->key, 0, 0, 0, 0};
        size += l4c(b + 7 + size, 0xcc, wheel, sizeof(wheel));
    }
    /* A full instruments + settings + equipment + wheel packet holds 109
     * bytes. Defer the extra record to its own sample when it cannot fit. */
    if (p->base_coding && p->sample_ms >= p->coding_due_ms) {
        /* ConfigM_Application_Coding. Default variant, all optional
         * features off, followed by the normal signal status. */
        const uint8_t coding[27] = {0};
        if (size + 8 + sizeof(coding) + (send_audio ? 8 : 0) <= sizeof(p->miso) - 7 - 4) {
            size += l4c(b + 7 + size, 0x49, coding, sizeof(coding));
            p->coding_due_ms = p->sample_ms + 1000;
        }
    }
    unsigned used = 3;
    if (size) {
        stw_be_p(b + 3, size);
        b[5] = 20;
        b[6] = 0x80;
        used += 4 + size;
    }
    if (send_audio) {
        /* Synthetic BAP AudioSD Status on the guest's RX channel 4.
         * LSG 0x31, FCT 0x0f, Normal + NoAnimation. */
        const uint8_t status[] = {0, 4, 6, 0x83, 0x4c, 0x4f, 0, 0};
        assert(used + sizeof(status) <= sizeof(p->miso) - 4);
        memcpy(b + used, status, sizeof(status));
        used += sizeof(status);
    }
    assert(used <= sizeof(p->miso) - 4);
    stw_be_p(b, used - 3);
}

static void kss_audio(KssPeer *p)
{
    uint8_t *b = p->miso;
    if (!p->audio_presence) {
        /* ConfigM_BAPStrecke and ConfigM_Installation_Coding, including
         * normal signal status. Keep these out of the instruments frame. */
        const uint8_t route[24] = {0}, installation[32] = {0};
        unsigned size = l4c(b + 7, 0x3e, route, sizeof(route));
        size += l4c(b + 7 + size, 0x41, installation, sizeof(installation));
        stw_be_p(b, 4 + size);
        stw_be_p(b + 3, size);
        b[5] = 20;
        b[6] = 0x80;
    } else {
        /* LUN 6, CID 0x11 is a little-endian availability vector. */
        stw_be_p(b, 8);
        stw_be_p(b + 3, 4);
        b[5] = 6;
        b[6] = 0x91;
        stl_le_p(b + 7, 2);
    }
}

/* SW0088 AudioSD properties in StatusAll order. FunctionList includes
 * Config, FunctionList, Heartbeat and FSG_OperationState only. */
enum { AUDIO_HEARTBEAT = 10 }; /* 100 ms units */
static const uint8_t audio_values[] = {
    3, 0, 0x31, 0, 4, 9,
    0x38, 0x01, 0, 0, 0, 0, 0, 0,
    AUDIO_HEARTBEAT, 0, 0
};
static const struct {
    uint8_t start, size;
} audio_properties[16] = {
    [1] = {0, sizeof(audio_values)}, [2] = {0, 6}, [3] = {6, 8},
    [4] = {14, 1}, [15] = {15, 2}
};

static bool kss_catalog_reply(KssPeer *p)
{
    uint8_t *b = p->miso;
    if (!p->audio_fct) {
        /* Coalesce repeated GETs, never interleave segments on slot zero. */
        static const uint8_t order[] = {2, 1, 3, 4, 15};
        for (unsigned i = 0; i < G_N_ELEMENTS(order); i++) {
            if (p->audio_pending & (1u << order[i])) {
                p->audio_fct = order[i];
                p->audio_pending &= ~(1u << order[i]);
                break;
            }
        }
        if (!p->audio_fct) {
            if (!p->heartbeat_due_ms ||
                qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL) < p->heartbeat_due_ms) {
                return false;
            }
            p->audio_fct = 4;
        }
    }

    unsigned fct = p->audio_fct;
    unsigned len = audio_properties[fct].size;
    unsigned offset = p->audio_offset;
    unsigned n = 0;
    uint8_t *data = b + 7;
    if (offset) {
        data[n++] = 0xc0 | ((offset - 4) / 7);
    } else {
        if (len > 6) {
            data[n++] = 0x80;
            data[n++] = len;
        }
        data[n++] = 0x4c;
        data[n++] = 0x40 | fct;
    }
    p->audio_chunk = MIN(8u - n, len - offset);
    memcpy(data + n, audio_values + audio_properties[fct].start + offset,
           p->audio_chunk);
    n += p->audio_chunk;
    stw_be_p(b, n + 4);
    stw_be_p(b + 3, n);
    b[5] = 6;
    b[6] = fct == 1 ? 0x84 : 0x83;
    return true;
}

static void kss_begin(KssPeer *p)
{
    uint8_t *b = p->miso;
    p->position = 0;
    /* A retry must retain the original value even across a step boundary. */
    if (p->retry) {
        return;
    }
    memset(b, 0xff, 128);
    b[2] = p->sequence;
    p->sending = p->next;
    stw_be_p(b, 0);
    if (p->sending == KSS_READY) {
        stw_be_p(b, 5);
        stw_be_p(b + 3, 1);
        b[5] = 7;
        b[6] = 0x88;
        b[7] = 2;
    } else if (p->sending == KSS_DATA) {
        uint8_t clamp[] = {p->ignition, 0};
        unsigned size = l4c(b + 7, 0x38, clamp, sizeof(clamp));
        stw_be_p(b, size + 4);
        stw_be_p(b + 3, size);
        b[5] = 20;
        b[6] = 0x80;
    } else if (p->sending == KSS_IDLE && p->running &&
               p->audio_node == AUDIO_CATALOG && kss_catalog_reply(p)) {
        p->sending = KSS_AUDIO_REPLY;
        p->retry = true;
    } else if (p->sending == KSS_IDLE && p->running && p->audio_config_pending) {
        /* Answer only the observed BAP_Config Get for AudioSD. */
        const uint8_t config[] = {0, 8, 6, 0x83, 0x4c, 0x42, 3, 0, 0x31, 0, 4, 9};
        stw_be_p(b, sizeof(config));
        memcpy(b + 3, config, sizeof(config));
        p->sending = KSS_AUDIO_REPLY;
        p->retry = true;
    } else if (p->sending == KSS_IDLE && p->running && p->audio_node &&
               qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL) >= p->audio_due_ms) {
        p->sending = KSS_AUDIO;
        kss_audio(p);
        p->retry = true;
    } else if (p->sending == KSS_IDLE && p->running &&
               (p->speed_kmh != UINT16_MAX || p->tach_rpm != UINT16_MAX ||
                p->clock_rome || p->italian || p->classic || p->pulse || p->base_coding ||
                p->equipment != UINT8_MAX || p->bap_audio) &&
               qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL) >= p->due_ms) {
        p->sending = KSS_INSTRUMENTS;
        kss_instruments(p, qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL));
        p->retry = true;
    } else if (p->sending >= KSS_RESTORE) {
        stw_be_p(b, 23);
        stw_be_p(b + 3, 19);
        b[5] = 7;
        b[6] = 0x83;
        b[7] = 1;   /* Application mode */
        b[8] = p->sending - KSS_RESTORE;
        memset(b + 9, 0, 17); /* Reserved byte and synthetic persistent data */
    }
    stl_be_p(b + 124, crc32(0, b, 124));
}

static bool kss_records_valid(const uint8_t *b)
{
    unsigned end = 3 + lduw_be_p(b);
    if (end > 124) {
        return false;
    }
    for (unsigned pos = 3; pos < end; ) {
        if (end - pos < 4) {
            return false;
        }
        pos += 4 + lduw_be_p(b + pos);
        if (pos > end) {
            return false;
        }
    }
    return true;
}

static void kss_receive(KssPeer *p)
{
    const uint8_t *b = p->mosi;
    unsigned end = 3 + lduw_be_p(b);
    if (p->seen && p->last_seq == b[2]) {
        p->duplicates++;
        return;
    }
    p->seen = true;
    p->last_seq = b[2];
    for (unsigned pos = 3; pos + 4 <= end; ) {
        unsigned size = lduw_be_p(b + pos);
        uint8_t lun = b[pos + 2], cid = b[pos + 3];
        pos += 4;
        /* No transaction is generated from partial application records. */
        if (lun == 7 && cid == 0x81 && size == 2 && b[pos] == 1 && !p->started) {
            fprintf(stderr, "KSS bench GSS ready seq=%u\n", b[2]);
            p->started = true;
            if (p->limit >= KSS_READY) {
                p->next = KSS_READY;
            }
        } else if (lun == 7 && cid == 0x84 && size == 18 && b[pos] == 1 &&
                   p->awaiting >= KSS_RESTORE && b[pos+1] == p->awaiting - KSS_RESTORE) {
            fprintf(stderr, "KSS bench GSS reply mode=1 sub=%u seq=%u\n", b[pos+1], b[2]);
            p->next = p->awaiting < p->limit ? p->awaiting + 1 : KSS_IDLE;
            if (p->next == KSS_COMM && p->ignition != 0xff) {
                p->next = KSS_DATA;
            }
            if (p->awaiting == KSS_RUN) {
                p->running = true;
                p->run_ms = qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL);
                p->audio_due_ms = p->run_ms + 250;
            }
            p->awaiting = KSS_OFF;
        } else if (lun == 6 && p->audio_node) {
            uint16_t header = size >= 2 ? lduw_be_p(b + pos) : 0;
            if (p->audio_tx++ < 128) {
                fprintf(stderr, "KSS BAP TX virtual_ms=%" PRId64 " cid=%02x bytes=%u"
                        " header=%04x seq=%u\n", qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL),
                        cid, size, header, b[2]);
            }
            if (p->running && cid == 0x83 && size == 2) {
                unsigned fct = header & 15;
                if (p->audio_node == AUDIO_CONFIGURED && header == 0x1c42) {
                    p->audio_config_pending = true;
                } else if (p->audio_node == AUDIO_CATALOG &&
                           (header & 0xfff0) == 0x1c40 && audio_properties[fct].size) {
                    p->audio_pending |= 1u << fct;
                }
            }
        } else if (lun == 7 && (p->accepted <= 64 || cid == 0x81 || cid == 0x84)) {
            fprintf(stderr, "KSS bench GSS record cid=%u size=%u code=%u seq=%u\n",
                    cid, size, size ? b[pos] : 0, b[2]);
        }
        pos += size;
    }
}

static uint8_t kss_shift(KssPeer *p, uint8_t tx)
{
    if (p->position < 128) {
        p->mosi[p->position] = tx;
        return p->miso[p->position++];
    }
    if (p->position != 128) {
        return 0xff;
    }
    p->position++;
    /* ldl_be_p returns signed int, zlib returns unsigned long. */
    uint32_t expected = crc32(0, p->mosi, 124);
    uint32_t received = ldl_be_p(p->mosi + 124);
    bool valid = expected == received && kss_records_valid(p->mosi);
    /* The two acknowledgements cover opposite directions. A missing
     * acknowledgement retransmits the same sequence on the next request. */
    if (tx == 0xd0) {
        p->acknowledged++;
        if (p->sending == KSS_AUDIO_REPLY) {
            fprintf(stderr, "KSS BAP answered virtual_ms=%" PRId64 " header=%04x seq=%u\n",
                    qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL), lduw_be_p(p->miso + 7), p->sequence);
            if (p->audio_node == AUDIO_CATALOG) {
                unsigned fct = p->audio_fct;
                p->audio_offset += p->audio_chunk;
                if (p->audio_offset == audio_properties[fct].size) {
                    /* Only an acknowledged StatusAll or Heartbeat starts
                     * the periodic signal. Config begins a fresh session. */
                    if (fct == 1 || fct == 4) {
                        p->heartbeat_due_ms = qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL) +
                                              AUDIO_HEARTBEAT * 100;
                    } else if (fct == 2) {
                        p->heartbeat_due_ms = 0;
                    }
                    p->audio_offset = 0;
                    p->audio_fct = 0;
                }
            }
            p->audio_config_pending = false;
            p->retry = false;
        } else if (p->sending == KSS_AUDIO) {
            int64_t now = qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL);
            fprintf(stderr, "KSS BAP RX virtual_ms=%" PRId64 " cid=%02x bytes=%u seq=%u\n",
                    now, p->miso[6], lduw_be_p(p->miso + 3), p->sequence);
            p->audio_presence = p->audio_node >= AUDIO_ADVERTISED && !p->audio_presence;
            p->audio_due_ms = now + (p->audio_node >= AUDIO_ADVERTISED ? 500 : 1000);
            p->retry = false;
        } else if (p->sending == KSS_INSTRUMENTS) {
            struct timespec host;
            clock_gettime(CLOCK_MONOTONIC, &host);
            int64_t now = qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL);
            fprintf(stderr, "KSS instruments us=%" PRIu64 " virtual_ms=%" PRId64
                    " sample_ms=%" PRId64 " speed=%d rpm=%d seq=%u command=%u\n",
                    (uint64_t)host.tv_sec * 1000000 + host.tv_nsec / 1000, now, p->sample_ms,
                    p->speed_kmh == UINT16_MAX ? -1 : (p->high ? p->speed_kmh : 0),
                    p->tach_rpm == UINT16_MAX ? -1 : (p->high ? p->tach_rpm : 0),
                    p->sequence, p->command);
            if (p->key || p->key_down) {
                fprintf(stderr, "KSS wheel sample_ms=%" PRId64 " key=%u seq=%u command=%u\n",
                        p->sample_ms, p->key, p->sequence, p->command);
            }
            p->key_down = p->key != 0;
            if (!p->key_down && p->command > p->confirmed) {
                uint32_t ack = cpu_to_le32(p->command);
                if (g_file_set_contents("vehicle.ack", (const char *)&ack, sizeof(ack), NULL)) {
                    p->confirmed = p->command;
                }
            }
            p->retry = false;
            bool frequent = p->speed_kmh != UINT16_MAX || p->tach_rpm != UINT16_MAX ||
                            p->mfl || p->pulse;
            p->due_ms = frequent ? now + 100 : p->run_ms + p->display_due_ms;
            if (p->base_coding && p->coding_due_ms <= p->sample_ms) {
                p->due_ms = now + 100;
            }
        } else if (p->sending == KSS_DATA) {
            fprintf(stderr, "KSS bench L4C KL15=%u crc=%04x seq=%u\n",
                    p->ignition, lduw_be_p(p->miso + 13), p->sequence);
            p->next = KSS_COMM;
        } else if (p->sending > KSS_IDLE) {
            fprintf(stderr, "KSS bench accepted=%s seq=%u\n",
                    kss_profiles[p->sending], p->sequence);
            if (p->sending == KSS_READY) {
                p->next = p->limit >= KSS_RESTORE ? KSS_RESTORE : KSS_IDLE;
            } else {
                p->next = KSS_IDLE;
                p->awaiting = p->sending;
            }
        }
        p->sequence++;
    }
    if (valid) {
        p->accepted++;
        kss_receive(p);
    } else {
        p->rejected++;
    }
    if (p->accepted + p->rejected <= 4 || !((p->accepted + p->rejected) % 512)) {
        fprintf(stderr, "KSS bench rx=%u bad=%u ack=%u duplicate=%u len=%u seq=%u status=%02x\n",
                p->accepted, p->rejected, p->acknowledged, p->duplicates,
                lduw_be_p(p->mosi), p->mosi[2], tx);
        if (!valid && p->rejected <= 4) {
            unsigned pad = 0;
            for (unsigned i = 3 + lduw_be_p(p->mosi); i < 124; i++) {
                pad += p->mosi[i] != 0xff;
            }
            fprintf(stderr, "KSS bench MOSI expected=%08x received=%08x padding=%u\n",
                    expected, received, pad);
        }
    }
    return valid ? 0xd0 : 0xe1;
}

typedef struct {
    PCIDevice pci;
    MemoryRegion mmio;
    uint32_t regs[1024];
    qemu_irq irq, ready;
    QEMUTimer *edge;
    bool requested, level, asserted;
    unsigned pending, burst, blocks, requests, sequences, bytes, overruns;
    KssPeer peer;
    uint8_t fifo[64];
    unsigned head;
} AplSpi;

static void spi_irq(AplSpi *s)
{
    bool rx = s->pending > (s->regs[0x48 / 4] & 63);
    bool active = (s->regs[0] & 0x80) &&
                  (((s->regs[1] & 1) && rx) || (s->regs[1] & 2));
    if (active != s->asserted) {
        s->asserted = active;
        if (s->irq) {
            qemu_set_irq(s->irq, active);
        } else {
            pci_set_irq(&s->pci, active);
        }
    }
}

static void spi_edge(void *opaque)
{
    AplSpi *s = opaque;
    s->level = s->requested && !s->level;
    qemu_set_irq(s->ready, s->level);
}

static void spi_schedule(AplSpi *s)
{
    /* One test interval is the wire time of 32 bytes at 1 MHz. */
    timer_mod(s->edge, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + 256000);
}

static void spi_request(void *opaque, int pin, int level)
{
    AplSpi *s = opaque;
    if (s->requested == !!level) {
        return;
    }
    s->requested = level;
    timer_del(s->edge);
    if (level) {
        s->requests++;
        s->blocks = 0;
        if (s->peer.limit) {
            kss_begin(&s->peer);
        }
        spi_schedule(s);
    } else {
        spi_edge(s);
        if (s->requests <= 2 || !(s->requests % 32)) {
            fprintf(stderr, "APL SPI1 requests %u sequences %u bytes %u overruns %u\n",
                    s->requests, s->sequences, s->bytes, s->overruns);
        }
    }
}

static void spi_drain(AplSpi *s)
{
    if (s->requested && s->blocks < 5 && s->burst == (s->blocks < 4 ? 32 : 1) &&
        !timer_pending(s->edge)) {
        if (++s->blocks == 5) {
            s->sequences++;
        }
        spi_schedule(s);
    }
    s->burst = 0;
}

static uint64_t spi_read(void *opaque, hwaddr off, unsigned size)
{
    AplSpi *s = opaque;
    uint32_t value = s->regs[off / 4];
    switch (off & ~3u) {
    case 0x08: /* SSSR */
        value = 0x24;
        if (s->pending) {
            value |= 8 | ((MIN(s->pending, 16u) - 1) << 12);
            if (s->pending > (s->regs[0x48 / 4] & 63)) {
                value |= 0x40;
            }
        }
        break;
    case 0x10: /* SSDR */
        value = 0xff;
        if (s->pending) {
            value = s->fifo[s->head];
            s->head = (s->head + 1) % 64;
            if (!--s->pending) {
                spi_drain(s);
            }
        }
        spi_irq(s);
        break;
    case 0x48: /* SSIRF */
        value = (s->pending << 8) | (value & 0xff);
        break;
    }
    return value >> (8 * (off & 3));
}

static void spi_write(void *opaque, hwaddr off, uint64_t value, unsigned size)
{
    AplSpi *s = opaque;
    unsigned shift = 8 * (off & 3);
    uint32_t mask = (UINT32_MAX >> (32 - size * 8)) << shift;
    switch (off & ~3u) {
    case 0x08:
    case 0x2fc:
        return;
    case 0x10:
        if ((s->regs[0] & 0x8f) == 0x87) {
            if (s->pending == 64) {
                s->overruns++;
            } else {
                s->fifo[(s->head + s->pending) % 64] =
                    s->peer.limit && s->requested ? kss_shift(&s->peer, value) : 0xff;
                s->pending++;
                s->burst++;
                s->bytes++;
            }
        }
        break;
    default:
        s->regs[off / 4] = (s->regs[off / 4] & ~mask) | ((value << shift) & mask);
        if (off < 4 && !(s->regs[0] & 0x80)) {
            s->pending = s->burst = 0;
        }
    }
    spi_irq(s);
}

static const MemoryRegionOps spi_ops = {
    .read = spi_read, .write = spi_write, .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 1, .max_access_size = 4 },
};

static void spi_realize(PCIDevice *pci, Error **errp)
{
    AplSpi *s = (AplSpi *)pci;
    if (s->peer.profile) {
        unsigned i;
        for (i = 0; i < G_N_ELEMENTS(kss_profiles); i++) {
            if (!strcmp(kss_profiles[i], s->peer.profile)) {
                break;
            }
        }
        if (i == G_N_ELEMENTS(kss_profiles) || PCI_FUNC(pci->devfn) != 1) {
            error_setg(errp, "Expected an SW0088 bench profile on SPI1");
            return;
        }
        s->peer.limit = i;
        s->peer.next = KSS_IDLE;
        fprintf(stderr, "KSS bench profile=%s\n", s->peer.profile);
    }
    if (s->peer.ignition != 0xff && (s->peer.ignition > 1 || s->peer.limit < KSS_COMM)) {
        error_setg(errp, "KL15 requires a comm/run peer and a boolean value");
        return;
    }
    if (s->peer.vehicle_input) {
        if (s->peer.speed_kmh != UINT16_MAX || s->peer.tach_rpm != UINT16_MAX) {
            error_setg(errp, "Live instruments and scheduled steps cannot share the same peer");
            return;
        }
        s->peer.speed_kmh = s->peer.tach_rpm = 0;
    }
    if (s->peer.equipment != UINT8_MAX && s->peer.equipment > 7) {
        error_setg(errp, "Unsupported MMI equipment mask");
        return;
    }
    if (s->peer.audio_node > AUDIO_CATALOG ||
        (s->peer.audio_node && (!s->peer.bap_audio || s->peer.equipment == UINT8_MAX ||
                                !(s->peer.equipment & 1)))) {
        error_setg(errp, "AudioSD node requires Audio equipment and BAP operating state");
        return;
    }
    if ((s->peer.clock_rome || s->peer.italian || s->peer.classic || s->peer.pulse ||
         s->peer.mfl || s->peer.base_coding || s->peer.equipment != UINT8_MAX ||
         s->peer.bap_audio) &&
        (s->peer.limit != KSS_RUN || s->peer.ignition != 1)) {
        error_setg(errp, "Display signals require RUN and KL15");
        return;
    }
    if ((s->peer.mfl && !s->peer.vehicle_input) ||
        (s->peer.pulse && (s->peer.vehicle_input || !display_key(s->peer.pulse)))) {
        error_setg(errp, "Select either a scheduled wheel key or live wheel input");
        return;
    }
    if ((s->peer.speed_kmh != UINT16_MAX || s->peer.tach_rpm != UINT16_MAX) &&
        (s->peer.limit != KSS_RUN || s->peer.ignition != 1 || !s->peer.hold_ms ||
         (s->peer.speed_kmh != UINT16_MAX && s->peer.speed_kmh > 300) ||
         (s->peer.tach_rpm != UINT16_MAX && s->peer.tach_rpm > 8000))) {
        error_setg(errp, "Instrument steps require RUN, KL15, 0..300 km/h and 0..8000 RPM");
        return;
    }
    pci->config[PCI_INTERRUPT_PIN] = 1 + PCI_FUNC(pci->devfn);
    if (PCI_FUNC(pci->devfn) == 1) {
        Object *io = object_resolve_path_type("", TYPE_IOAPIC, NULL);
        if (!io) {
            error_setg(errp, "SPI1 requires one virtual IOAPIC");
            return;
        }
        if (s->peer.clock_rome) {
            /* QEMU 11.1 restricts the GLib API to 2.66. Refuse the UTC fallback. */
            s->peer.zone = g_time_zone_new("Europe/Rome");
            if (strcmp(g_time_zone_get_identifier(s->peer.zone), "Europe/Rome")) {
                g_clear_pointer(&s->peer.zone, g_time_zone_unref);
                error_setg(errp, "Europe/Rome time zone is unavailable");
                return;
            }
        }
        /* Q35 routes both eMMC and this function to the same legacy line. */
        pci->config[PCI_INTERRUPT_LINE] = 17;
        pci->wmask[PCI_INTERRUPT_LINE] = 0;
        s->irq = qdev_get_gpio_in(DEVICE(io), 17);
        s->edge = timer_new_ns(QEMU_CLOCK_VIRTUAL, spi_edge, s);
        qdev_init_gpio_in_named(DEVICE(pci), spi_request, "request", 1);
        qdev_init_gpio_out_named(DEVICE(pci), &s->ready, "stimulus", 1);
    }
    s->regs[0x204 / 4] = 7;
    s->regs[0x2fc / 4] = 0x120;
    memory_region_init_io(&s->mmio, OBJECT(s), &spi_ops, s, "lpss-spi", 4096);
    pci_register_bar(pci, 0, PCI_BASE_ADDRESS_SPACE_MEMORY |
                     PCI_BASE_ADDRESS_MEM_TYPE_64, &s->mmio);
}

static void spi_exit(PCIDevice *pci)
{
    AplSpi *s = (AplSpi *)pci;
    g_clear_pointer(&s->peer.zone, g_time_zone_unref);
    if (s->edge) {
        timer_free(s->edge);
        qemu_set_irq(s->irq, 0);
    }
}

static const Property spi_props[] = {
    DEFINE_PROP_STRING("x-kss-bench", AplSpi, peer.profile),
    DEFINE_PROP_UINT8("x-kl15", AplSpi, peer.ignition, 0xff),
    DEFINE_PROP_BOOL("x-vehicle-input", AplSpi, peer.vehicle_input, false),
    DEFINE_PROP_BOOL("x-clock-rome", AplSpi, peer.clock_rome, false),
    DEFINE_PROP_BOOL("x-italian", AplSpi, peer.italian, false),
    DEFINE_PROP_BOOL("x-classic", AplSpi, peer.classic, false),
    DEFINE_PROP_BOOL("x-base-coding", AplSpi, peer.base_coding, false),
    DEFINE_PROP_BOOL("x-bap-audio", AplSpi, peer.bap_audio, false),
    DEFINE_PROP_UINT8("x-audio-node", AplSpi, peer.audio_node, AUDIO_OFF),
    DEFINE_PROP_UINT8("x-mmi-equipment", AplSpi, peer.equipment, UINT8_MAX),
    DEFINE_PROP_BOOL("x-mfl", AplSpi, peer.mfl, false),
    DEFINE_PROP_UINT8("x-mfl-key", AplSpi, peer.pulse, 0),
    DEFINE_PROP_UINT16("x-speed-kmh", AplSpi, peer.speed_kmh, UINT16_MAX),
    DEFINE_PROP_UINT16("x-tach-rpm", AplSpi, peer.tach_rpm, UINT16_MAX),
    DEFINE_PROP_UINT32("x-step-ms", AplSpi, peer.step_ms, 26000),
    DEFINE_PROP_UINT32("x-hold-ms", AplSpi, peer.hold_ms, 14000),
};

static void spi_class(ObjectClass *oc, const void *variant)
{
    PCIDeviceClass *pc = PCI_DEVICE_CLASS(oc);
    device_class_set_props(DEVICE_CLASS(oc), spi_props);
    pc->realize = spi_realize;
    pc->exit = spi_exit;
    pc->class_id = 0x1180;
    pc->vendor_id = PCI_VENDOR_ID_INTEL;
    pc->device_id = (uintptr_t)variant;
}

#define APL_SPI(n) { .name = "apollo-spi" #n, .parent = TYPE_PCI_DEVICE, \
    .instance_size = sizeof(AplSpi), .class_init = spi_class, \
    .class_data = (void *)(0x5ac2 + 2 * (n)), \
    .interfaces = (const InterfaceInfo[]) {{ INTERFACE_CONVENTIONAL_PCI_DEVICE }, { }} }

static const TypeInfo types[] = {
    { .name = "apollo-ub940", .parent = TYPE_I2C_SLAVE,
      .instance_init = receiver_init,
      .instance_size = sizeof(DisplayReceiver), .class_init = receiver_class },
    { .name = "apollo-audio", .parent = TYPE_I2C_SLAVE,
      .instance_size = sizeof(AudioRegisters), .class_init = audio_class },
    APL_I2C(0), APL_I2C(1), APL_I2C(2), APL_I2C(3),
    APL_SPI(0), APL_SPI(1),
};

DEFINE_TYPES(types)
