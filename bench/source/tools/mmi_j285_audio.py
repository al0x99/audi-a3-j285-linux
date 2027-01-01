# /// script
# requires-python = ">=3.12"
# dependencies = ["unicorn==2.1.4", "websockets==17.4"]
# ///
"""Isolated P3853 and SW0088 AudioSD exchange without a vehicle transport."""
import argparse
import asyncio
import hashlib
import json
import os
import struct
import sys

from unicorn import (Uc, UcError, UC_ARCH_ARM64, UC_ARCH_X86, UC_HOOK_CODE, UC_MODE_ARM, UC_MODE_64,
                     UC_PROT_EXEC, UC_PROT_READ, UC_PROT_WRITE, arm64_const as arm, x86_const as x86)
from websockets.asyncio.client import unix_connect
from websockets.exceptions import WebSocketException

from mmi_j285 import decompress_lz4, stage1
from mmi_j285_board import media_id
from mmi_j285_fpk import LOCAL, RETURN, execute, load_pages, pointer


NATIVE = LOCAL / "estrazione-p3853/Volumi/209-sys_root_C1/usr/bin/native_bl"
NATIVE_SHA = "47c672ebc464fb82e8b5ad17537520c2fe7019d2ffbd61468352cdd4033513da"
# Isolated process memory. Virtual calls terminate in the local event queue.
BUS, LOGGER, CHANNEL = 0x4000000, 0x4000200, 0x4000400
LOGIC, RSI, SOURCE = 0x4000800, 0x4001000, 0x4001300
FSG, EVENT, OBJECT, BUFFER = 0x4002000, 0x4005000, 0x4005080, 0x4005100
STACK, DISPATCH, SUBSCRIBE, TRACE = 0x401f000, 0x4700000, 0x4700004, 0x4700008


class AudioSD:
    """Execute the ARM64 callbacks and capture the message at the codec output."""

    def __init__(self):
        self.cpu = cpu = Uc(UC_ARCH_ARM64, UC_MODE_ARM)
        pages = (0x3b8000, 0x77f000, 0x92d000, 0x92f000, 0x930000, 0x931000,
                 0xb30000, 0xb3d000, 0xb7a000, 0xc4e000, 0x1757000, 0x1817000,
                 0x1819000, 0x1835000, 0x1bf1000, 0x1bf6000, 0x1bf7000, 0x320f000, 0x3221000)
        load_pages(cpu, NATIVE.read_bytes(), 0, NATIVE_SHA, ((page, 4096) for page in pages))
        for address, size in ((0x3c8c000, 4096), (0x3c93000, 4096), (0x3c98000, 4096),
                              (0x3d17000, 4096), (BUS, 0x20000)):
            cpu.mem_map(address, size, UC_PROT_READ | UC_PROT_WRITE)
        cpu.mem_map(DISPATCH, 4096, UC_PROT_READ | UC_PROT_EXEC)

        def link(address, value):
            cpu.mem_write(address, struct.pack("<Q", value))

        for slot in (0x3c8c058, 0x3c93f48, 0x3c98ef8):
            link(slot, LOGGER)
        cpu.mem_write(LOGGER + 0x68, struct.pack("<h", 5))
        link(0x3c98fa0, LOGGER + 0x80)
        cpu.mem_write(LOGGER + 0x80, os.urandom(8))
        link(0x3d179a0, BUS)
        link(BUS, BUS + 0x80)
        link(BUS + 0x80, DISPATCH)
        link(BUS + 0xa8, SUBSCRIBE)
        link(CHANNEL, CHANNEL + 0x80)
        link(CHANNEL + 0x98, TRACE)
        for address in (DISPATCH, SUBSCRIBE, TRACE, 0x3b82e0, 0x77fff0):
            cpu.hook_add(UC_HOOK_CODE, self.runtime, begin=address, end=address)
        self.event = None
        self.call(0xb30b70, LOGIC)
        self.call(0x1817a30, CHANNEL, BUFFER, BUFFER + 1, BUFFER + 2, BUFFER + 3)
        self.block = bytes(cpu.mem_read(BUFFER, 4))

    def runtime(self, cpu, pc, _size, _data):
        x0, x1, x2 = (cpu.reg_read(arm.UC_ARM64_REG_X0 + i) for i in range(3))
        if pc == SUBSCRIBE and (x0, x1, x2) == (BUS, LOGIC, 0):
            pass
        elif pc == DISPATCH and x0 == BUS and x1 in (0xc3d, 0xc3e, 0xae5, 0xd26):
            size = {0xae5: 8, 0xd26: 4}.get(x1, 0)
            values = bytes(cpu.mem_read(x2, size)) if size else b""
            self.event = (x1, values)
        elif pc == TRACE and x0 == CHANNEL:
            cpu.reg_write(arm.UC_ARM64_REG_X0, LOGGER)
        elif pc == 0x3b82e0 and x0 == 8:  # FunctionList buffer
            cpu.reg_write(arm.UC_ARM64_REG_X0, BUFFER)
        elif pc == 0x3b82e0 and x0 == 16:  # single Status allocation
            cpu.mem_write(OBJECT, bytes(16))
            cpu.reg_write(arm.UC_ARM64_REG_X0, OBJECT)
        elif pc == 0x77fff0 and x1 == 2 and STACK - 256 <= x0 < STACK:  # empty vector append
            cpu.mem_write(BUFFER, bytes(2))
            cpu.mem_write(x0, struct.pack("<QQQ", BUFFER, BUFFER + 2, BUFFER + 2))
        else:
            raise ValueError(f"Unexpected AudioSD runtime request at {pc:#x}")
        cpu.reg_write(arm.UC_ARM64_REG_PC, cpu.reg_read(arm.UC_ARM64_REG_LR))

    def call(self, address, *args, end=RETURN):
        self.event = None
        self.cpu.reg_write(arm.UC_ARM64_REG_SP, STACK)
        self.cpu.reg_write(arm.UC_ARM64_REG_LR, RETURN)
        for i, value in enumerate(args):
            self.cpu.reg_write(arm.UC_ARM64_REG_X0 + i, value)
        execute(self.cpu, address, end, arm.UC_ARM64_REG_PC)
        return self.event

    def encode(self, event):
        if not event or event[0] != 0xae5:
            raise ValueError("Missing native AudioSD status event")
        cpu = self.cpu
        cpu.mem_write(EVENT, event[1])
        # Stop after the state cache is updated. The live FSG queue and its
        # initialization sequence are independent of this isolated codec test.
        self.call(0x92dd50, FSG, EVENT, end=0x92dddc)
        if pointer(cpu, OBJECT) != 0x3b7e150 or cpu.mem_read(OBJECT + 8, 1) != b"\x01":
            raise ValueError("Invalid native AudioSD status object")
        self.call(0x1835e20, OBJECT, CHANNEL, end=0x1835ef0)
        return self.payload(15, 3, 2)

    def power(self, value):
        if type(value) is not int or value not in range(4):
            raise ValueError("Invalid power state")
        return self.encode(self.call(0xb309a0, LOGIC, value))

    def connected(self):
        # The host provides the asynchronous subscription, like the event queue.
        self.call(0xb3db00, RSI, end=0xb3db68)

    def source_changed(self):
        event = self.call(0xc4e910, RSI + 0x1e0, SOURCE)
        if not event:
            return None
        if event != (0xc3e, b""):
            raise ValueError("Unexpected source event")
        state = self.call(0xb30700, LOGIC)
        return self.encode(state) if state else None

    def disconnected(self):
        if self.call(0xc4e9e0, RSI + 0x1e0) != (0xc3d, b""):
            raise ValueError("Unexpected disconnect event")
        return self.encode(self.call(0xb30820, LOGIC))

    def payload(self, function, request, size):
        # The third argument is a native_bl request type, not a wire opcode.
        cpu = self.cpu
        fct, kind, vector = (cpu.reg_read(arm.UC_ARM64_REG_X1 + i) for i in range(3))
        if ((fct, kind) != (function, request) or pointer(cpu, vector) != BUFFER
                or pointer(cpu, vector + 8) != BUFFER + size):
            raise ValueError("Unexpected AudioSD codec output")
        return bytes(cpu.mem_read(BUFFER, size))

    def capabilities(self, brand, display):
        """Use explicit bench fixtures. Never infer the vehicle configuration from a filename."""
        if any(type(n) is not int or not 0 <= n <= 255 for n in (brand, display)):
            raise ValueError("Invalid vehicle or display configuration")
        cpu = self.cpu
        config = EVENT + 0x20
        cpu.mem_write(config, bytes(16))
        self.call(0xb7a550, config, brand)
        event = self.call(0xb7a570, config, display)
        if not event or event[0] != 0xd26:
            raise ValueError("Missing native function list selection")
        kind, = struct.unpack("<I", event[1])
        self.call(0x931090, FSG, kind, end=0x92fb30)
        self.call(0x1bf1350, FSG + 0x2a20, CHANNEL, end=0x1bf13bc)
        payload = self.payload(3, 2, 8)
        self.call(0x1bf6e60, 15, BUFFER, 8)
        return kind, payload, cpu.reg_read(arm.UC_ARM64_REG_X0) == 1


class AudioReceiver:
    """SW0088 task 15, with host transport and IPC endpoints kept in process."""

    def __init__(self, block):
        ram = stage1()[1]
        self.cpu = cpu = Uc(UC_ARCH_X86, UC_MODE_64)
        for slot, address, digest in (
            (15, 0x10000, "766daaffcbb043ee9ad6095ddac3bfdc9f5cfa59bf933190f66054bf98d41d1c"),
            (16, 0x2ac000, "58b203f79eb785324c969f89fa35c28f07ece8aab74c15920bea4158beb88948"),
        ):
            offset, _, packed, size = struct.unpack_from("<4I", ram, 16 + 24 * slot)
            image = decompress_lz4(ram[offset:offset + packed], size)
            if hashlib.sha256(image).hexdigest() != digest:
                raise ValueError(f"Unknown SW0088 AudioSD section {slot}")
            if slot == 15:
                cpu.mem_map(address, 0x1e0000, UC_PROT_READ | UC_PROT_EXEC)
                cpu.mem_map(0x1f0000, 0xbc000, UC_PROT_READ)
            else:
                cpu.mem_map(address, 0xa0000, UC_PROT_READ | UC_PROT_WRITE)
            cpu.mem_write(address, bytes(image))
        cpu.mem_map(BUS, 0x20000, UC_PROT_READ | UC_PROT_WRITE)
        self.tx = []
        self.rx = []
        self.notifications = []
        for pc in (0x20948, 0x21200, 0x86ffc, 0x87142, 0x873ec, 0x8753a):
            cpu.hook_add(UC_HOOK_CODE, self.transport, begin=pc, end=pc)
        if self.call(0x8ae28, 0x31) or self.state() != 1:
            raise ValueError("AudioSD client did not initialize")
        if self.call(0x8ae38, 0x31) or self.state() != 2:
            raise ValueError("AudioSD client did not enter configuration")
        self.call(0x8ed28)
        if (1, 26, b"\x1c\x42") not in self.tx:
            raise ValueError("AudioSD client did not request configuration")
        # Use the protocol version from the receiving descriptor and the
        # FBlock returned by the P3853 routine. This is a local exchange.
        self.version = bytes(cpu.mem_read(0x22cd6e, 2)) + block
        self.receive(2, self.version)

    def state(self):
        return int.from_bytes(self.cpu.mem_read(0x300550, 4), "little")

    def transport(self, cpu, pc, _size, _data):
        a, b, d, e, f = (cpu.reg_read(reg) for reg in (
            x86.UC_X86_REG_RDI, x86.UC_X86_REG_RSI, x86.UC_X86_REG_RDX,
            x86.UC_X86_REG_RCX, x86.UC_X86_REG_R8))
        if pc == 0x86ffc and e <= 8:
            self.tx.append((a, b, bytes(cpu.mem_read(d, e))))
        elif pc == 0x873ec and f <= 8:
            self.rx.append((a, b, d, bytes(cpu.mem_read(e, f))))
        elif pc in (0x87142, 0x8753a):
            self.notifications.append((pc, a, b, d))
        elif pc not in (0x20948, 0x21200):  # single-threaded lock/unlock
            raise ValueError(f"Unexpected AudioSD transfer at {pc:#x}")
        cpu.reg_write(x86.UC_X86_REG_RAX, int(pc == 0x86ffc))
        rsp = cpu.reg_read(x86.UC_X86_REG_RSP)
        cpu.reg_write(x86.UC_X86_REG_RIP, pointer(cpu, rsp))
        cpu.reg_write(x86.UC_X86_REG_RSP, rsp + 8)

    def call(self, pc, *args):
        cpu = self.cpu
        for reg, value in zip((x86.UC_X86_REG_RDI, x86.UC_X86_REG_RSI,
                               x86.UC_X86_REG_RDX, x86.UC_X86_REG_RCX), args):
            cpu.reg_write(reg, value)
        cpu.reg_write(x86.UC_X86_REG_RSP, STACK - 8)
        cpu.mem_write(STACK - 8, struct.pack("<Q", RETURN))
        execute(cpu, pc, RETURN, x86.UC_X86_REG_RIP)
        return cpu.reg_read(x86.UC_X86_REG_RAX) & 0xffffffff

    def packet(self, channel, data):
        if not 1 <= len(data) <= 8:
            raise ValueError("Invalid local AudioSD packet")
        self.cpu.mem_write(BUS + 0x20, data)
        self.call(0x8d914, 1, channel, BUS + 0x20, len(data))
        self.call(0x8d7a3)

    def receive(self, function, payload):
        if len(payload) != {2: 6, 15: 2}.get(function):
            raise ValueError("Invalid local AudioSD payload")
        start = len(self.rx)
        self.packet(4, bytes((0x4c, 0x40 | function)) + payload)
        if self.rx[start:] != [(0x31, function, 0, payload)] or self.state() != 3:
            raise ValueError(f"SW0088 did not deliver AudioSD function {function} to IPC")

    def catalog(self, functions, status):
        """Exchange the bench's minimal catalog and check the receiver's cache."""
        # Advertise only the four properties actually provided by this bench.
        mask = b"\x38\x01" + bytes(6)
        if (len(status) != 2 or len(functions) != 8 or
                any((a & b) != b for a, b in zip(functions, mask))):
            raise ValueError("Missing bench properties in AudioSD function list")
        if self.call(0x8a6f4, 0x31, 1, 2):
            raise ValueError("SW0088 did not request the AudioSD catalog")
        # Config and GetAll share a transmit timer. Let the client send its
        # own request before supplying the reply, as on the paired bench.
        for _ in range(10):
            self.call(0x8ed28)
            if self.tx[-1] == (1, 26, b"\x1c\x41"):
                break
        else:
            raise ValueError("Timeout waiting for AudioSD GetAll")
        payload = self.version + mask + b"\x0a" + status
        self.packet(5, bytes((0x80, len(payload), 0x4c, 0x41)) + payload[:4])
        for number, start in enumerate(range(4, len(payload), 7)):
            self.packet(5, bytes((0xc0 + number,)) + payload[start:start + 7])
        self.call(0x8ed28)
        if (0x87142, 0x31, 1, 0) not in self.notifications:
            raise ValueError("Missing AudioSD catalog completion")
        for fid, expected in ((3, mask), (15, status)):
            pos = len(self.rx)
            if (self.call(0x8a6f4, 0x31, fid, 2) or self.state() != 3 or
                    self.rx[pos:] != [(0x31, fid, 0, expected)]):
                raise ValueError(f"SW0088 cache mismatch for AudioSD function {fid}")
        return mask


def active_source(targets, groups, sources):
    """Match the subscribed MAIN line. An arbitrary USB listing is insufficient."""
    def match(rows, **fields):
        matches = [row for row in rows if all(row.get(key) == value for key, value in fields.items())]
        if len(matches) > 1:
            raise ValueError("Ambiguous EntertainmentControl response")
        return matches[0] if matches else None

    target = match(targets, type="MAIN")
    if target is None or not target.get("activeGroup"):
        return None
    group = match(groups, relatedTargetType="MAIN", id=media_id(target["activeGroup"]))
    if group is None or not group.get("activeSource"):
        return None
    return match(sources, relatedTargetType="MAIN", id=media_id(group["activeSource"]))


async def snapshot(ws):
    """Retrieve a bounded, read-only RUDI sample. Keep no media titles or identifiers."""
    request_id = 0

    async def read(service, path):
        nonlocal request_id
        request_id += 1
        await ws.send(json.dumps(dict(type="actionRequest", service=service, path=path,
                                      requestId=request_id, command="retrieve", headers=None, body={})))
        message = json.loads(await ws.recv())
        if (not isinstance(message, dict) or message.get("requestId") != request_id
                or message.get("type") != "actionResponse" or message.get("service") != service
                or message.get("statusCode") != 200 or not isinstance(message.get("body"), dict)):
            raise ValueError(f"Service unavailable: {service}{path}")
        data = message["body"].get("data")
        if not isinstance(data, list) or not all(isinstance(row, dict) for row in data):
            raise ValueError(f"Expected a collection: {service}{path}")
        return data

    def state(rows, name, key):
        selected, = (row for row in rows if row.get("name") == name)
        return selected.get(key)

    clamps = await read("/power", "/clamps")
    mmi = await read("/power", "/mmistates")
    displays = await read("/power", "/displays")
    if (state(clamps, "Clamp_15", "isActive") is not True or state(clamps, "Clamp_S", "isActive") is not True
            or state(mmi, "Main", "state") != "ON" or state(displays, "Display1", "state") != "On"):
        raise ValueError("Normal operation not verified from the bench ignition and display")
    service = "/entertainmentcontrol"
    targets = await read(service, "/targets")
    groups = await read(service, "/groups")
    sources = await read(service, "/sources")
    source = active_source(targets, groups, sources)
    if source is None:
        return None
    # Recheck the references after reading the sources in case MAIN was changing owners.
    groups = await read(service, "/groups")
    targets = await read(service, "/targets")
    if active_source(targets, groups, sources) is not source:
        raise ValueError("MAIN changed during the sample")
    return {name: source[name] for name in ("type", "sourceState") if isinstance(source.get(name), str)}


async def live_input(paired):
    path = LOCAL / ("j285/research-0088/live/r.sock" if paired else "backend/rudi.sock")
    origin = "http://localhost:3857" if paired else "http://localhost:3853"
    if not path.is_socket():
        raise ValueError("The selected P3853 lab is offline")
    before = path.stat()
    if before.st_uid != os.getuid():
        raise ValueError("Unexpected local MMI owner")
    async with asyncio.timeout(4):
        async with unix_connect(str(path), uri="ws://localhost:14713/", origin=origin,
                                compression=None, max_size=2097152, close_timeout=.5) as ws:
            data = await snapshot(ws)
    after = path.stat()
    if (before.st_ino, before.st_ctime_ns) != (after.st_ino, after.st_ctime_ns):
        raise ValueError("The lab session changed during the sample")
    return data


def check():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--rudi", action="store_true", help="Read the existing P3853 RUDI lab")
    mode.add_argument("--paired", action="store_true", help="Read only the P3853 currently paired with SW0088")
    args = parser.parse_args()
    codec = AudioSD()
    print("P3853 native_bl   AudioSD", codec.block.hex(" "))
    if codec.block != b"\x31\x00\x04\x09":
        raise ValueError("Unexpected AudioSD block")
    variants = {}
    for mode_name, display in (("AudiTop", 0), ("AudiFpk", 3)):
        kind, payload, present = codec.capabilities(1, display)
        if not present or kind != (3 if display == 3 else 2):
            raise ValueError("Missing AudioSD operation status in the function list")
        variants[mode_name] = payload
        print(f"Fixture {mode_name:<9} {payload.hex(' ')}  Fct 15 available")
    receiver = AudioReceiver(codec.block)
    if args.rudi or args.paired:
        source = asyncio.run(live_input(args.paired))
        # The bench maps live ignition and display values to NormalOperation.
        # The original callback decides whether the audio service is operative.
        status = codec.power(0)
        codec.connected()
        if source is not None:
            status = codec.source_changed()
        print("Read-only RUDI   ", "paired" if args.paired else "standalone",
              "MAIN", source or "no matching source")
        sequence = [status]
        print("ARM64 codec       Fct 15", status.hex(" "))
    else:
        sequence = [codec.power(0)]
        if codec.source_changed() is not None:
            raise ValueError("Source event before connection")
        codec.connected()
        sequence.append(codec.source_changed())
        if codec.source_changed() is not None:
            raise ValueError("Duplicate operation status")
        sequence.append(codec.disconnected())
        if sequence != [b"\x03\0", b"\0\0", b"\x03\0"]:
            raise ValueError("Unexpected service state sequence")
        print("Fixture Fct 15   ", " -> ".join(data.hex(" ") for data in sequence))
    mask = receiver.catalog(variants["AudiFpk"], sequence[0])
    print("SW0088 GetAll     reduced lab list", mask.hex(" "), "cached Fct 3 and 15")
    for status in sequence[1:]:
        receiver.receive(15, status)
    print("SW0088 task 15    configured, IPC Fct 15", " -> ".join(data.hex(" ") for _, fid, _, data in receiver.rx if fid == 15))
    print("Scope             isolated callbacks, codec and receiver, local transport and IPC sinks")


if __name__ == "__main__":
    try:
        check()
    except (OSError, ValueError, UcError, WebSocketException) as error:
        sys.exit(f"AudioSD check failed: {error}")

