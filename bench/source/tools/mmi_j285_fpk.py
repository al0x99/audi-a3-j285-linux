# /// script
# requires-python = ">=3.12"
# dependencies = ["unicorn==2.1.4"]
# ///
"""Run the P3853 display annotation writer and check its output with the SW0088 reader."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import struct
import sys

from unicorn import (Uc, UcError, UC_ARCH_ARM64, UC_ARCH_X86, UC_HOOK_CODE, UC_MODE_ARM,
                     UC_MODE_64, UC_PROT_EXEC, UC_PROT_READ, UC_PROT_WRITE)
from unicorn import arm64_const as arm, x86_const as x86

from mmi_j285 import decompress_lz4, stage1


LOCAL = Path(__file__).resolve().parents[1] / ".local-mmi"
MANAGER = LOCAL / "estrazione-p3853/Volumi/209-sys_root_C1/usr/bin/mcp_displaymanager"
MANAGER_SHA = "93a552861bdba98a9c093658c468452ae5d8ce6b475f3533a73fd10af0010a63"
GTF_SHA = "d6be18fd914645a4244eb7b9e4e3fa6f712300b714feac2d5332790f92035d63"
SURFACE = 1920 * 2 * 3
BAND = 500 * 3
RETURN = 0x4800000


def load_pages(cpu, data, base, expected, regions):
    if hashlib.sha256(data).hexdigest() != expected:
        raise ValueError("Unrecognized display firmware")
    for address, length in regions:
        cpu.mem_map(address, length, UC_PROT_READ | UC_PROT_EXEC)
        cpu.mem_write(address, bytes(data[address - base:address - base + length]))


def pointer(cpu, address):
    return struct.unpack("<Q", cpu.mem_read(address, 8))[0]


def execute(cpu, address, end, pc):
    try:
        cpu.emu_start(address, end, timeout=100_000, count=100_000)
    except UcError as error:
        raise ValueError(f"Display routine {address:#x} stopped at {cpu.reg_read(pc):#x}") from error
    if cpu.reg_read(pc) != end:
        raise ValueError(f"Display routine {address:#x} did not finish")


def validate_hmi(hmi):
    if len(hmi) != SURFACE or not hmi.startswith(b"A\x00\x02"):
        raise ValueError("Expected the two HMI RGB lines")
    size, count, reserved, length, recipient = struct.unpack_from("<HBBHB", hmi, 4)
    if ((count, reserved, recipient) != (1, 0, 1) or size != length + 3 or 8 + size > BAND
            or not hmi[11:11 + length].startswith(b"V2-") or hmi[10 + length] != 124):
        raise ValueError("Invalid BrowserFpk V2 message")
    return hmi[8:8 + size]


def validate_layer(pixels):
    """BrowserFpk packs the layer description in the high nibbles of RGB."""
    if len(pixels) != SURFACE:
        raise ValueError("Invalid DisplayManager surface size")
    # One package for recipient 2. Each plain layer occupies 21 bytes.
    header = bytes((pixels[i] & 240) | (pixels[i + 1] >> 4) for i in range(0, 26, 2))
    size, count, reserved, length, recipient, version, layers = struct.unpack_from("<HBBHBBB", header, 4)
    if (header[:4] != b"A\x00\x02\x00" or (count, reserved, recipient, version) != (1, 0, 2, 240)
            or size != length + 3 or not layers or length < 2 + 21 * layers or 8 + size > BAND):
        raise ValueError("Invalid BrowserFpk layer header")
    end = 2 * (8 + size)
    if any(v & 15 != 7 for v in pixels[:end]):
        raise ValueError("Incomplete BrowserFpk layer")
    layers_data = bytes((pixels[i] & 240) | (pixels[i + 1] >> 4) for i in range(26, end, 2))
    # Only the unscaled, opaque Browser_Cluster surface has the two HMI lines at y=720.
    for offset in range(0, layers * 21, 21):
        layer, display, source, alpha, *rects, effect = struct.unpack_from(">4B8HB", layers_data, offset)
        if effect:
            break
        if (layer, display, source, alpha) == (3, 1, 8, 255) and rects == [0, 0, 1920, 722] * 2:
            return
    raise ValueError("No matching Browser_Cluster layer")


class Compositor:
    """Run the original ARM64 FPK draw up to the RGB texture submission."""

    def __init__(self):
        self.cpu = cpu = Uc(UC_ARCH_ARM64, UC_MODE_ARM)
        load_pages(cpu, MANAGER.read_bytes(), 0, MANAGER_SHA,
                   ((0x2a000, 8192), (0x94000, 8192), (0x9d000, 8192), (0xd8000, 16384)))
        cpu.mem_map(0x1e6000, 0x4000, UC_PROT_READ | UC_PROT_WRITE)
        cpu.mem_map(0x400000, 0x40000, UC_PROT_READ | UC_PROT_WRITE)
        self.heap = 0x410000
        self.manager = 0x400000
        self.wrapper = self.manager + 0x1198
        # Standalone data for the logger and C runtime, in guest memory only.
        cpu.mem_write(0x1e68a8, struct.pack("<Q", 0x403000))
        cpu.mem_write(0x403068, struct.pack("<h", 5))
        cpu.mem_write(0x1e6808, struct.pack("<Q", 0x403100))
        cpu.mem_write(0x403100, os.urandom(8))
        cpu.hook_add(UC_HOOK_CODE, self.runtime, begin=0x2a000, end=0x2bfff)
        # Offscreen wrapper, sender 4, video error correction enabled. No GL context.
        self.call(0x9daf0, self.wrapper, 0, 4, 1, 0)
        self.context = pointer(cpu, self.wrapper + 16)
        self.frame = 0

    def runtime(self, cpu, pc, _size, _data):
        address = cpu.reg_read(arm.UC_ARM64_REG_X0)
        length = cpu.reg_read(arm.UC_ARM64_REG_X2)
        if pc == 0x2b220 and 0 < address <= BAND:  # malloc
            block = self.heap
            self.heap += (address + 15) & ~15
            if self.heap > 0x420000:
                raise ValueError("Unexpected graphics allocation")
            cpu.reg_write(arm.UC_ARM64_REG_X0, block)
        elif pc == 0x2a0e0 and 0x410000 <= address <= address + length <= self.heap:  # memset
            cpu.mem_write(address, bytes([cpu.reg_read(arm.UC_ARM64_REG_X1) & 255]) * length)
        else:
            raise ValueError("Unexpected display runtime request")
        cpu.reg_write(arm.UC_ARM64_REG_PC, cpu.reg_read(arm.UC_ARM64_REG_LR))

    def call(self, address, *args, end=RETURN):
        cpu = self.cpu
        cpu.reg_write(arm.UC_ARM64_REG_SP, 0x43f000)
        cpu.reg_write(arm.UC_ARM64_REG_LR, RETURN)
        for i, value in enumerate(args):
            cpu.reg_write(arm.UC_ARM64_REG_X0 + i, value)
        execute(cpu, address, end, arm.UC_ARM64_REG_PC)
        return cpu.reg_read(arm.UC_ARM64_REG_X0)

    def compose(self, hmi):
        validate_hmi(hmi)
        cpu = self.cpu
        wrapper = self.call(0x94cf0, self.manager, end=0x9ded0)
        texture = cpu.reg_read(arm.UC_ARM64_REG_X1)
        if (wrapper != self.wrapper or cpu.reg_read(arm.UC_ARM64_REG_X2) != BAND
                or texture != pointer(cpu, self.context + 8)):
            raise ValueError("Unexpected display texture")
        payload = bytes(cpu.mem_read(pointer(cpu, self.context), 51))
        rgb = hmi[:BAND] + bytes(cpu.mem_read(texture, BAND)) + hmi[2 * BAND:]
        if (payload[:4] != bytes((65, 11, 4, self.frame & 255))
                or payload[4:8] != b"+\x00\x03\x00" or self.call(0x9de50, self.wrapper) != 1):
            raise ValueError("Unexpected display packet sequence")
        self.frame += 1
        rgbx = bytearray(1920 * 2 * 4)
        for channel in range(3):
            rgbx[channel::4] = rgb[channel::3]
        return bytes(rgbx), payload


class Reader:
    """Read both senders with the x86 graphics routines in the original RGBX mode."""

    def __init__(self):
        ram = stage1()[1]
        data = bytearray()
        for slot in range(36, 50):
            start, _, packed, size = struct.unpack_from("<4I", ram, 16 + 24 * slot)
            data.extend(decompress_lz4(ram[start:start + packed], size))
        self.cpu = cpu = Uc(UC_ARCH_X86, UC_MODE_64)
        load_pages(cpu, data, 0x10000, GTF_SHA, ((0x116a000, 8192), (0x1fab000, 4096), (0x1c8d000, 4096)))
        cpu.mem_map(0x4000000, 0x40000, UC_PROT_READ | UC_PROT_WRITE)
        self.heap = 0x4010000
        cpu.hook_add(UC_HOOK_CODE, self.allocate, begin=0x1c8d923, end=0x1c8d923)
        if self.call(0x116a4b8, 0x4000000) != 1:
            raise ValueError("Display reader did not initialize")
        self.context = pointer(cpu, 0x4000000)
        if self.call(0x116a6e6, self.context, 3) != 1:
            raise ValueError("RGBX mode unavailable")

    def allocate(self, cpu, _pc, _size, _data):
        length = cpu.reg_read(x86.UC_X86_REG_RDI)
        if length not in (0x78, 0x10e0) or self.heap + length > 0x4020000:
            raise ValueError("Unexpected video reader allocation")
        cpu.reg_write(x86.UC_X86_REG_RAX, self.heap)
        self.heap += (length + 15) & ~15
        stack = cpu.reg_read(x86.UC_X86_REG_RSP)
        cpu.reg_write(x86.UC_X86_REG_RIP, pointer(cpu, stack))
        cpu.reg_write(x86.UC_X86_REG_RSP, stack + 8)

    def call(self, address, *args):
        cpu = self.cpu
        cpu.mem_write(0x403eff8, struct.pack("<Q", RETURN))
        cpu.reg_write(x86.UC_X86_REG_RSP, 0x403eff8)
        for reg, value in zip((x86.UC_X86_REG_RDI, x86.UC_X86_REG_RSI, x86.UC_X86_REG_RDX), args):
            cpu.reg_write(reg, value)
        execute(cpu, address, RETURN, x86.UC_X86_REG_RIP)
        return cpu.reg_read(x86.UC_X86_REG_RAX)

    def packet(self, sender):
        if self.call(0x116a855, self.context, sender) != 1:
            return None
        number = self.call(0x116a956, self.context)
        start = self.call(0x116a720, self.context)
        end = self.cpu.reg_read(x86.UC_X86_REG_RDX)
        if not 0x4010000 <= start < end <= self.heap or end - start > BAND:
            raise ValueError("Invalid display payload range")
        iterator = 0x4000020
        self.cpu.mem_write(iterator, struct.pack("<QQ", start, end))
        if self.call(0x116a9fa, iterator) != 1:
            raise ValueError("Empty packet")
        return number, bytes(self.cpu.mem_read(start, end - start))

    def decode(self, rgbx):
        if len(rgbx) != 15360:
            raise ValueError("Expected two 1920-pixel RGBX lines")
        self.cpu.mem_write(0x4020000, rgbx)
        if self.call(0x116a55d, self.context, 0x4020000, len(rgbx)) != 1:
            raise ValueError("Video lines rejected")
        mask = int.from_bytes(self.cpu.mem_read(self.context + 0x14, 4), "little")
        return mask, self.packet(4), self.packet(2)


def check(folders):
    samples = []
    for folder in folders:
        for path in sorted(folder.glob("fpk-*.rgb")):
            if path.stat().st_size != SURFACE * 2:
                raise ValueError(f"Invalid surface length in {path.name}")
            pair = path.read_bytes()
            header = json.loads(path.with_suffix(".json").read_bytes())
            if (header["source"] != "BrowserFpk" or header["format"] != "RGB24"
                    or header["sha256"] != hashlib.sha256(pair).hexdigest()):
                raise ValueError(f"Invalid recording in {path.name}")
            validate_layer(pair[SURFACE:])
            samples.append(pair[:SURFACE])
    if not samples:
        raise ValueError("No recorded BrowserFpk surfaces")
    device, reader = Compositor(), Reader()
    for i in range(max(300, len(samples))):
        hmi = samples[i % len(samples)]
        pixels, dm = device.compose(hmi)
        if i % 2:
            pixels = bytearray(pixels)
            pixels[3::4] = b"\xff" * 3840
        result = reader.decode(bytes(pixels))
        if result != (6, (i & 255, dm[8:]), (hmi[3], validate_hmi(hmi))):
            raise ValueError(f"SW0088 disagrees with P3853 at frame {i}")
    print(f"P3853 to J285 0088: {len(samples)} samples, {device.frame} exact DM and HMI pairs")
    for expected in (0, 2, 4):
        lines = bytearray(15360)
        if expected:
            start = 0 if expected == 2 else 2000
            lines[start:start + 2000] = pixels[start:start + 2000]
        mask, dm_result, hmi_result = reader.decode(bytes(lines))
        if mask != expected or bool(dm_result) != (expected == 4) or bool(hmi_result) != (expected == 2):
            raise ValueError(f"Unexpected sender for mask {expected}")
    print("Empty, HMI-only and DM-only surfaces identified separately")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("folders", metavar="FOLDER", type=Path, nargs="+")
    try:
        check(parser.parse_args().folders)
    except (OSError, ValueError, KeyError, UcError) as error:
        sys.exit(str(error))
