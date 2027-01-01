/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Link the emulated Apollo Lake xHCI controller to the SAMV71B guest.
 * Only EP0 and the two high-speed bulk endpoints are wired. */
#include "qemu/osdep.h"
#include "qapi/error.h"
#include "hw/usb/usb.h"
#include "hw/core/qdev-properties.h"
#include "hw/core/qdev-properties-system.h"
#include "qemu/module.h"
#include "qemu/timer.h"
#include "chardev/char-fe.h"
#include "migration/vmstate.h"
#include "mmi_usb_link.h"

typedef struct {
    USBDevice dev;
    CharFrontend link;
    MmiPacket packet;
    MmiPacket setup;
    USBPacket *pending, *transmit;
    MmiPacket incoming;
    uint32_t tx_seq;
    bool queued;
    QEMUTimer *dispatch, *watchdog;
    unsigned used, length, seq, address_seq;
    bool addressed, scheduled;
} SamUsb;

static bool forward(SamUsb *s, MmiPacket *p)
{
    return qemu_chr_fe_write(&s->link, (const uint8_t *)p, sizeof(*p)) == sizeof(*p);
}

static void sam_complete(SamUsb *s, int status)
{
    USBPacket *p = s->pending;
    s->pending = NULL;
    timer_del(s->watchdog);
    if (p) {
        p->status = status;
        usb_generic_async_ctrl_complete(&s->dev, p);
    }
}

static void sam_timeout(void *opaque)
{
    SamUsb *s = opaque;
    sam_complete(s, USB_RET_IOERROR);
}

static void dispatch(void *opaque)
{
    SamUsb *s = opaque;
    if (s->scheduled) {
        MmiPacket p = { .op = MMI_SETUP, .length = 8, .seq = s->address_seq,
                        .data = { 0, USB_REQ_SET_ADDRESS, s->dev.addr } };
        s->scheduled = false;
        if (!forward(s, &p)) {
            sam_complete(s, USB_RET_IOERROR);
        }
    } else if (s->pending && !forward(s, &s->setup)) {
        sam_complete(s, USB_RET_IOERROR);
    }
}

static int sam_can_read(void *opaque)
{
    SamUsb *s = opaque;
    return sizeof(s->packet) - s->used;
}

static void bulk_send(SamUsb *s)
{
    USBPacket *p = s->transmit;
    MmiPacket msg = { .op = MMI_OUT, .ep = 1, .seq = ++s->seq };
    s->tx_seq = msg.seq;
    msg.length = MIN(sizeof(msg.data), p->iov.size - p->actual_length);
    usb_packet_copy(p, msg.data, msg.length);
    if (!forward(s, &msg)) {
        s->transmit = NULL;
        p->status = USB_RET_IOERROR;
    }
}

static void sam_read(void *opaque, const uint8_t *buf, int size)
{
    SamUsb *s = opaque;
    MmiPacket *f = &s->packet;
    USBDevice *dev = &s->dev;
    if (size <= 0 || size > sam_can_read(s)) {
        return;
    }
    memcpy((uint8_t *)f + s->used, buf, size);
    s->used += size;
    if (s->used < sizeof(*f)) {
        return;
    }
    s->used = 0;
    if (f->length > sizeof(f->data)) {
        return;
    }
    if (f->ep == 1 && f->op == MMI_DONE && s->transmit &&
        f->seq == s->tx_seq) {
        USBPacket *p = s->transmit;
        if (p->actual_length < p->iov.size) {
            bulk_send(s);
            if (s->transmit) {
                return;
            }
        } else {
            s->transmit = NULL;
            p->status = USB_RET_SUCCESS;
        }
        usb_packet_complete(dev, p);
        return;
    }
    if (f->ep == 2 && f->op == MMI_IN && !s->queued) {
        s->incoming = *f;
        s->queued = true;
        usb_wakeup(usb_ep_get(dev, USB_TOKEN_IN, 2), 0);
        return;
    }
    if (f->ep) {
        return;
    }
    if (f->op == MMI_ATTACH && !dev->attached) {
        usb_device_attach(dev, &error_fatal);
    } else if (f->op == MMI_IN && f->seq == s->address_seq && !s->addressed) {
        s->addressed = true;
        if (s->pending) {
            timer_mod(s->dispatch, qemu_clock_get_ms(QEMU_CLOCK_REALTIME) + 1);
        }
    } else if (s->pending && f->seq == s->setup.seq) {
        USBPacket *p = s->pending;
        unsigned n = MIN(f->length, s->length - p->actual_length);
        if (f->op != MMI_IN) {
            sam_complete(s, USB_RET_STALL);
            return;
        }
        memcpy(dev->data_buf + p->actual_length, f->data, n);
        p->actual_length += n;
        if (f->length < 64 || p->actual_length == s->length) {
            sam_complete(s, USB_RET_SUCCESS);
        }
    }
}

static void sam_reset(USBDevice *dev)
{
    SamUsb *s = (SamUsb *)dev;
    MmiPacket reset = { .op = MMI_RESET, .seq = ++s->seq };
    s->scheduled = false;
    s->queued = false;
    s->transmit = NULL;
    s->addressed = true;
    timer_del(s->dispatch);
    forward(s, &reset);
}

static void sam_control(USBDevice *dev, USBPacket *p, int request, int value,
                        int index, int length, uint8_t *data)
{
    SamUsb *s = (SamUsb *)dev;
    if (request == (DeviceOutRequest | USB_REQ_SET_ADDRESS)) {
        dev->addr = value & 127;
        s->address_seq = ++s->seq;
        s->addressed = false;
        s->scheduled = true;
        timer_mod(s->dispatch, qemu_clock_get_ms(QEMU_CLOCK_REALTIME) + 8);
        return;
    }
    if (!p || s->pending || length < 0 || length > sizeof(dev->data_buf) ||
        (length && !(request & 0x8000))) {
        if (p) {
            p->status = USB_RET_STALL;
        }
        return;
    }
    s->pending = p;
    s->length = length;
    s->setup = (MmiPacket){ .op = MMI_SETUP, .length = 8, .seq = ++s->seq,
        .data = { request >> 8, request, value, value >> 8,
                  index, index >> 8, length, length >> 8 } };
    p->actual_length = 0;
    p->status = USB_RET_ASYNC;
    timer_mod(s->watchdog, qemu_clock_get_ms(QEMU_CLOCK_REALTIME) + 1500);
    if (s->addressed) {
        timer_mod(s->dispatch, qemu_clock_get_ms(QEMU_CLOCK_REALTIME) + 1);
    }
}

static void sam_cancel(USBDevice *dev, USBPacket *p)
{
    SamUsb *s = (SamUsb *)dev;
    if (p == s->transmit) {
        s->transmit = NULL;
    }
    if (p == s->pending) {
        s->pending = NULL;
        timer_del(s->watchdog);
    }
}

static void sam_data(USBDevice *dev, USBPacket *p)
{
    SamUsb *s = (SamUsb *)dev;
    if (p->pid == USB_TOKEN_OUT && p->ep->nr == 1 && !s->transmit) {
        s->transmit = p;
        p->status = USB_RET_ASYNC;
        bulk_send(s);
    } else if (p->pid == USB_TOKEN_IN && p->ep->nr == 2 && s->queued) {
        MmiPacket done = { .op = MMI_DONE, .ep = 2, .seq = s->incoming.seq };
        size_t available = p->iov.size - p->actual_length;
        usb_packet_copy(p, s->incoming.data, MIN(available, s->incoming.length));
        s->queued = false;
        if (!forward(s, &done)) {
            p->status = USB_RET_IOERROR;
        } else if (s->incoming.length > available) {
            p->status = USB_RET_BABBLE;
        }
    } else {
        p->status = USB_RET_NAK;
    }
}

static void sam_realize(USBDevice *dev, Error **errp)
{
    SamUsb *s = (SamUsb *)dev;
    dev->auto_attach = 0;
    dev->speedmask = USB_SPEED_MASK_HIGH;
    if (!qemu_chr_fe_backend_connected(&s->link)) {
        error_setg(errp, "sam-usb needs an isolated chardev");
        return;
    }
    usb_ep_set_type(dev, USB_TOKEN_OUT, 1, USB_ENDPOINT_XFER_BULK);
    usb_ep_set_type(dev, USB_TOKEN_IN, 2, USB_ENDPOINT_XFER_BULK);
    usb_ep_set_ifnum(dev, USB_TOKEN_OUT, 1, 0);
    usb_ep_set_ifnum(dev, USB_TOKEN_IN, 2, 0);
    usb_ep_set_max_packet_size(dev, USB_TOKEN_OUT, 1, 512);
    usb_ep_set_max_packet_size(dev, USB_TOKEN_IN, 2, 512);
    s->dispatch = timer_new_ms(QEMU_CLOCK_REALTIME, dispatch, s);
    s->watchdog = timer_new_ms(QEMU_CLOCK_REALTIME, sam_timeout, s);
    qemu_chr_fe_set_handlers(&s->link, sam_can_read, sam_read, NULL, NULL, s, NULL, true);
}

static void sam_unrealize(USBDevice *dev)
{
    SamUsb *s = (SamUsb *)dev;
    qemu_chr_fe_set_handlers(&s->link, NULL, NULL, NULL, NULL, NULL, NULL, false);
    timer_free(s->dispatch);
    timer_free(s->watchdog);
}

static const Property sam_props[] = {
    DEFINE_PROP_CHR("chardev", SamUsb, link),
};

static const VMStateDescription vmstate_sam_usb = {
    .name = "sam-usb",
    .unmigratable = 1,
};

static void sam_class_init(ObjectClass *oc, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(oc);
    USBDeviceClass *uc = USB_DEVICE_CLASS(oc);
    uc->realize = sam_realize;
    uc->unrealize = sam_unrealize;
    uc->product_desc = "SAMV71B USBHS companion";
    uc->handle_reset = sam_reset;
    uc->handle_control = sam_control;
    uc->cancel_packet = sam_cancel;
    uc->handle_data = sam_data;
    dc->vmsd = &vmstate_sam_usb;
    set_bit(DEVICE_CATEGORY_USB, dc->categories);
    device_class_set_props(dc, sam_props);
}

static const TypeInfo sam_info = {
    .name = "sam-usb",
    .parent = TYPE_USB_DEVICE,
    .instance_size = sizeof(SamUsb),
    .class_init = sam_class_init,
};

static void sam_register_types(void)
{
    type_register_static(&sam_info);
}

type_init(sam_register_types)
