# /// script
# requires-python = ">=3.12"
# dependencies = ["unicorn==2.1.4"]
# ///
"""Exercise TI mailbox2 from independent ARM cores with synthetic test messages."""
from collections import deque
import ctypes
import hashlib
from pathlib import Path
import struct
import subprocess
import tempfile

from unicorn import Uc, UC_ARCH_ARM, UC_MODE_ARM, UC_MODE_THUMB, UC_MODE_MCLASS, UC_PROT_READ, UC_PROT_WRITE
from unicorn import arm_const as arm

SOURCE = Path(__file__).resolve()
DATA = SOURCE.parents[1] / "firmware-extracted/Data"
DT_HASH = "c7c64b5ff3582af39db771b319db97df38c846d19247da40d0fb8f7c960d08aa"
NODE = "/ocp/mailbox@4883a000"
DEPTH = 4  # Model parameter, not specified by the P3853 device tree.


def require(condition, label):
    if not condition:
        raise RuntimeError(label)


def topology(work):
    tree = work / "board.dtb"
    for image in ("STDB", "EMB"):
        for index in ("2", "3"):
            path = DATA / f"CP.{image}_20211129-1742" / index / f"{image}.bin"
            with path.open("rb") as stream:
                stream.seek(0x2D73D0)
                data = stream.read(98195)
            require(hashlib.sha256(data).hexdigest() == DT_HASH, f"Unexpected DTB in {path}")
    tree.write_bytes(data)

    def get(node, prop, kind="u"):
        return subprocess.check_output(["fdtget", "-t", kind, tree, node, prop], text=True).strip()

    def cells(node, prop):
        return tuple(map(int, get(node, prop).split()))

    require(get(NODE, "compatible", "s") == "ti,omap4-mailbox" and get(NODE, "status", "s") == "okay",
            "Wrong mailbox binding")
    base, size = cells(NODE, "reg")
    users, = cells(NODE, "ti,mbox-num-users")
    count, = cells(NODE, "ti,mbox-num-fifos")
    require((base, size, users, count) == (0x4883A000, 512, 4, 12), "Unexpected mailbox geometry")
    channels = {}
    for name in ("dsp", "cpv", "cpr"):
        node = f"{NODE}/mbox_easylink_{name}"
        tx, irq, user = cells(node, "ti,mbox-tx")
        rx, rx_irq, rx_user = cells(node, "ti,mbox-rx")
        require(get(node, "status", "s") == "okay" and (irq, user, rx_irq, rx_user) == (0, 0, 0, 0),
                f"Unexpected MPU route for {name}")
        channels[name] = (tx, rx)
    require(len({q for pair in channels.values() for q in pair}) == 6, "Overlapping queues")
    print(f"P3853 DTB 4/4 | mailbox2 {base:#x} | {users} users | {count} FIFOs")
    return base, users, count, channels


class Mailbox:
    # Register layout from Linux drivers/mailbox/omap-mailbox.c, type OMAP4.
    def __init__(self, users, count):
        self.queues = [deque() for _ in range(count)]
        self.masks = [0] * users
        self.pending = [0] * users
        self.transactions = 0

    def levels(self):
        return sum(((bool(q) | ((len(q) < DEPTH) << 1)) << (2*i)) for i, q in enumerate(self.queues))

    def status(self, user):
        self.pending[user] |= self.levels() & self.masks[user]
        return self.pending[user] & self.masks[user]

    def read(self, cpu, off, width, context):
        require(width == 4 and off % 4 == 0, "Invalid MMIO read")
        for start in (0x40, 0x80, 0xC0):
            if start <= off < start + 4*len(self.queues):
                q = self.queues[(off - start)//4]
                if start == 0x80:
                    return int(len(q) == DEPTH)
                if start == 0xC0:
                    return len(q)
                require(q, "FIFO underflow")
                self.transactions += 1
                return q.popleft()
        if 0x100 <= off < 0x100 + 16*len(self.masks):
            user, reg = divmod(off - 0x100, 16)
            if reg == 4:
                return self.status(user)
            if reg == 0:
                return self.pending[user] | self.levels()
            return self.masks[user]
        raise ValueError(f"Unknown MMIO read {off:#x}")

    def write(self, cpu, off, width, value, context):
        require(width == 4 and off % 4 == 0, "Invalid MMIO write")
        if 0x40 <= off < 0x40 + 4*len(self.queues):
            q = self.queues[(off - 0x40)//4]
            require(len(q) < DEPTH, "FIFO overflow")
            q.append(value)
            self.transactions += 1
            return
        require(0x100 <= off < 0x100 + 16*len(self.masks), f"Unknown MMIO write {off:#x}")
        user, reg = divmod(off - 0x100, 16)
        if reg == 4:
            self.pending[user] &= ~value
        elif reg == 8:
            self.masks[user] |= value
        elif reg == 12:
            self.masks[user] &= ~value
        else:
            raise ValueError("Unsupported IRQ write")


def compile_client(work, model):
    obj, binary = work / "step.o", work / model
    subprocess.run(["clang", "--target=arm-none-eabi", "-mcpu=" + model, "-ffreestanding", "-mfloat-abi=soft", "-Wall", "-Wextra", "-Werror", "-O2",
                    "-fno-unwind-tables", "-c", SOURCE.with_suffix(".c"), "-o", obj], check=True)
    irq = ["--section-start=.irq=0x10800"] if model == "cortex-a15" else []
    subprocess.run(["ld.lld", "-Ttext=0x10000", *irq, "--oformat=binary", "-o", binary, obj], check=True)
    return binary.read_bytes()


class Core:
    def __init__(self, code, thumb, base, box, shared):
        self.base = base
        self.entry = 0x10000 + int(thumb)
        self.cpu = cpu = Uc(UC_ARCH_ARM, UC_MODE_THUMB | UC_MODE_MCLASS if thumb else UC_MODE_ARM)
        cpu.ctl_set_cpu_model(arm.UC_CPU_ARM_CORTEX_M4 if thumb else arm.UC_CPU_ARM_CORTEX_A15)
        cpu.mem_map(0x10000, 0x4000)
        require(len(code) < 0x1000, "Client exceeds executable page")
        cpu.mem_write(0x10000, code)
        if not thumb:
            cpu.reg_write(arm.UC_ARM_REG_CPSR, 0x13)
            cpu.mem_write(0x12100, struct.pack("<III", base, 0, 0))
        cpu.mem_map_ptr(0x20000000, 4096, UC_PROT_READ | UC_PROT_WRITE, ctypes.addressof(shared))
        cpu.mmio_map(base, 4096, box.read, None, box.write, None)

    def deliver_irq(self, level):
        # The lab substitutes the crossbar/GIC. The ARM handler and its
        # exception return run on the emulated A15 with a banked IRQ stack.
        cpu = self.cpu
        old = cpu.reg_read(arm.UC_ARM_REG_CPSR)
        require(level and not old & 0x80, "Absent or masked IRQ")
        resume = cpu.reg_read(arm.UC_ARM_REG_PC)
        cpu.reg_write(arm.UC_ARM_REG_CPSR, (old & ~0x1F) | 0x92)
        cpu.reg_write(arm.UC_ARM_REG_SPSR, old)
        cpu.reg_write(arm.UC_ARM_REG_SP, 0x13000)
        cpu.reg_write(arm.UC_ARM_REG_LR, resume + 4)
        cpu.emu_start(0x10800, resume, count=64)
        require(cpu.reg_read(arm.UC_ARM_REG_PC) == resume and cpu.reg_read(arm.UC_ARM_REG_CPSR) == old,
                "IRQ did not restore ARM state")
        status, calls = struct.unpack("<II", cpu.mem_read(0x12104, 8))
        require(status == level, "IRQ handler saw inconsistent status")
        return calls

    def step(self, link, op, seq=0):
        cpu = self.cpu
        cpu.mem_write(0x12000, struct.pack("<4I", *link))
        for reg, value in ((arm.UC_ARM_REG_R0, self.base), (arm.UC_ARM_REG_R1, 0x12000),
                           (arm.UC_ARM_REG_R2, op), (arm.UC_ARM_REG_R3, seq),
                           (arm.UC_ARM_REG_SP, 0x14000), (arm.UC_ARM_REG_LR, 0x11000 | (self.entry & 1))):
            cpu.reg_write(reg, value)
        cpu.emu_start(self.entry, 0x11000, count=256)
        require(cpu.reg_read(arm.UC_ARM_REG_PC) == 0x11000, "ARM client did not return")
        return cpu.reg_read(arm.UC_ARM_REG_R0)


def create_bus(work):
    base, users, count, channels = topology(work)
    shared = ctypes.create_string_buffer(4096)
    box = Mailbox(users, count)
    host = Core(compile_client(work, "cortex-a15"), False, base, box, shared)
    thumb = compile_client(work, "cortex-m4")
    links = []
    for slot, (name, (tx, rx)) in enumerate(channels.items()):
        # Remote users are synthetic. Even the DSP is represented by an M4 test client.
        peer = Core(thumb, True, base, box, shared)
        local, remote = (tx, rx, 0, slot), (rx, tx, slot + 1, slot)
        host.step(local, 0)
        peer.step(remote, 0)
        links.append((local, peer, remote))
        print(f"{name.upper()} TX {tx} RX {rx} | synthetic peer {slot+1}")
    return shared, box, host, links


def notify(bus, ipu, seq):
    # Synthetic doorbell only. IPU1/2 use the lab's CPV/CPR routing assumption.
    shared, box, host, links = bus
    local, peer, remote = links[ipu]
    require(host.step(local, 1, seq) == 1, "Mailbox send failed")
    require(peer.step(remote, 2, seq) == 1, "Mailbox peer rejected notification")
    host.deliver_irq(box.status(0))
    require(host.step(local, 4, seq) == 1 and not box.status(0), "Mailbox receipt missing")


def run(work):
    shared, box, host, links = create_bus(work)
    rounds = 64
    for batch in range(rounds):
        for local, peer, remote in links:
            seq = (local[3]+1)*0x10000 + batch*DEPTH
            for i in range(DEPTH):
                require(host.step(local, 1, seq+i) == i+1, "Write count")
            require(host.step(local, 1, seq+DEPTH) == 0, "Full queue accepted extra message")
            require(peer.step(remote, 5) == 1 << (2*local[0]), "Peer IRQ mismatch")
        require(host.step(links[0][0], 5) == 0, "Unexpected MPU interrupt before reply")
        for local, peer, remote in reversed(links):
            seq = (local[3]+1)*0x10000 + batch*DEPTH
            for i in range(DEPTH):
                require(peer.step(remote, 2, seq+i) == 1, "Peer data or ordering mismatch")
                if i == 0:
                    irq_count = host.deliver_irq(box.status(0))
                    require(host.step(local, 3) == 1, "Missing space notification")
            require(peer.step(remote, 5) == 0, "Peer interrupt did not clear")
        require(host.step(links[0][0], 5) == sum(1 << (2*r) for (_, r, _, _), _, _ in links), "MPU IRQ mismatch")
        for local, _, _ in links:
            seq = (local[3]+1)*0x10000 + batch*DEPTH
            for i in range(DEPTH):
                require(host.step(local, 4, seq+i) == 1, "MPU data or ordering mismatch")
        require(not any(box.queues) and not host.step(links[0][0], 5), "Pending data after drain")
    total = rounds*len(links)*DEPTH
    require(box.transactions == total*4, "Unexpected message count")
    require(irq_count == rounds*len(links), "Missing ARM IRQ delivery")
    print(f"PASS {irq_count} A15 interrupt handler entries and returns (synthetic delivery)")
    print(f"PASS {total} round trips | {box.transactions} message accesses | {rounds*len(links)} full queues recovered")
    # Negative controls run after the throughput counters, using only fixture data.
    local, peer, remote = links[0]
    _, unrelated, other = links[1]
    require(host.step(local, 1, 100) == 1, "Negative control send")
    require(unrelated.step(other, 5) == 0 and unrelated.step(other, 2, 100) == 0,
            "Unrelated receiver observed a message")
    shared[0] = bytes([shared[0][0] ^ 1])
    require(peer.step(remote, 2, 100) == 0, "Corruption undetected")
    require(host.step(local, 1, 101) == 1 and peer.step(remote, 2, 102) == 0, "Sequence mismatch undetected")
    require(not any(box.queues) and not host.step(local, 5), "Unexpected response to bad message")
    print("PASS isolated receiver | corrupted buffer rejected | wrong sequence rejected")
    print("Synthetic MMIO and shared RAM only. No ECD, HiSIP, physical IRQ or vehicle.")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="mmi-mailbox-") as directory:
        run(Path(directory))
