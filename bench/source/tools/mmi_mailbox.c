// Bare-metal mailbox client for the isolated P3853 lab. No vehicle protocol.
typedef unsigned int u32;
struct link {
    u32 tx, rx, user, slot;
};

#define REG(offset) (*(volatile u32 *)(base + (offset)))
#define MESSAGE(q) REG(0x40 + 4 * (q))
#define FULL(q) REG(0x80 + 4 * (q))
#define COUNT(q) REG(0xc0 + 4 * (q))
#define STATUS REG(0x104 + 16 * link->user)
#define ENABLE REG(0x108 + 16 * link->user)
#define DISABLE REG(0x10c + 16 * link->user)

// The shared buffer layout and sequence numbers are strictly test fixtures.
u32 step(u32 base, const struct link *link, u32 op, u32 seq) {
    u32 tx = link->tx, rx = link->rx;
    u32 incoming = 1u << (2 * rx), space = 2u << (2 * tx);
    volatile u32 *shared = (volatile u32 *)(0x20000000u + link->slot * 256);
    switch (op) {
    case 0:
        ENABLE = incoming;
        return ENABLE;
    case 1:
        if (FULL(tx)) {
            ENABLE = space;
            return 0;
        }
        shared[seq % 4] = seq ^ 0x13572468u;
        __asm__ volatile ("dmb sy" ::: "memory");
        MESSAGE(tx) = seq;
        return COUNT(tx);
    case 2:
        if (!(STATUS & incoming) || !COUNT(rx) || FULL(tx)) return 0;
        if (MESSAGE(rx) != seq) return 0;
        __asm__ volatile ("dmb sy" ::: "memory");
        if (shared[seq % 4] != (seq ^ 0x13572468u)) return 0;
        shared[4 + seq % 4] = seq ^ 0x24681357u;
        __asm__ volatile ("dmb sy" ::: "memory");
        MESSAGE(tx) = seq;
        if (!COUNT(rx)) STATUS = incoming;
        return 1;
    case 3:
        if (!(STATUS & space)) return 0;
        DISABLE = space;
        STATUS = space;
        return !(STATUS & space);
    case 4:
        if (!(STATUS & incoming) || !COUNT(rx) || MESSAGE(rx) != seq) return 0;
        __asm__ volatile ("dmb sy" ::: "memory");
        if (shared[4 + seq % 4] != (seq ^ 0x24681357u)) return 0;
        if (!COUNT(rx)) STATUS = incoming;
        return 1;
    default:
        return STATUS;
    }
}

#if defined(__ARM_ARCH_7A__)
// The harness delivers a level IRQ at a scheduling boundary. The interrupt
// handler snapshots user 0, then the foreground code drains and acknowledges.
__attribute__((interrupt("IRQ"),section(".irq")))
void mailbox_irq(void) {
    volatile u32 *state = (volatile u32 *)0x12100u;
    u32 base = state[0];
    state[1] = REG(0x104);
    state[2]++;
}
#endif
