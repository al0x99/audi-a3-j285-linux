/* Private, point-to-point connection between the two offline QEMU machines.
 * Frame length is fixed. No host USB devices or network interfaces are used. */
#ifndef MMI_USB_LINK_H
#define MMI_USB_LINK_H

enum {
    MMI_ATTACH = 1, MMI_RESET, MMI_SETUP, MMI_IN, MMI_OUT, MMI_DONE, MMI_STALL
};
typedef struct {
    uint8_t op;
    uint8_t ep;
    uint16_t length;
    uint32_t seq;
    uint8_t data[512];
} MmiPacket;
G_STATIC_ASSERT(sizeof(MmiPacket) == 520);

#endif
