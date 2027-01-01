# /// script
# requires-python = ">=3.12"
# dependencies = ["websockets==17.4"]
# ///
"""Run the unmodified J285 0088 binaries on a local, disposable Apollo Lake model."""

import argparse
import asyncio
import base64
from contextlib import contextmanager, nullcontext
import fcntl
import hashlib
from http.client import HTTPConnection, HTTPResponse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shlex
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time

from mmi_j285 import (ASSETS_SHA256, _adapter, decompress_lz4, ethernet_firmware, image,
                      kss_firmware, stage1, stage2)
from mmi_rstp import LOCAL, guest, running

TOOLS = Path(__file__).resolve().parent
EMU = LOCAL / "j285/qemu-apl"
QEMU = EMU / "qemu-system-x86_64"
SECTOR = 512
DATA = 0x2000
STAGE2 = 0x592000
PROGRAMS = ("diagnosis", "imgdec", "rstp", "fpkkombisync2server", "bootprofiler_get_results",
            "comm_forwarder_rstp_remote", "logtransfer", "testtools/play-wav")
EXPECTED = ("diagnosis", "rstp", "fpkkombisync2server", "comm_forwarder_rstp_remote", "logtransfer")
HMI_REGIONS = (("GSS IPC", 15, 15), ("DRM display", 30, 30), ("GTF2 / ESEL", 36, 49),
               ("Audio", 52, 52))
HMI_LABELS = ("CAssetManager::init() done", "loading main scene", "loading scenes done",
              "first frame initialization", "initial update for main scene", "waiting for start_hmi()",
              "start_hmi(%d)", "starting main loop...", "first frame prepare begin",
              "first frame initialization: done", "first frame prepare end: %ldms",
              "Gtf2Started", "LastModeSentWaitingForHmiUpdate", "AppHmiReady",
              "HMI_RenderingOn", "HMI_MainUnit_Connected")
PRESENT_APIS = ("eglSwapBuffers", "eglSwapBuffersWithDamageEXT", "eglSwapBuffersRegionNOK", "eglCopyBuffers")
EGL_APIS = ("eglGetDisplay", "eglInitialize", "eglChooseConfig", "eglCreateWindowSurface",
            "eglCreateContext", "eglMakeCurrent", "eglGetProcAddress", *PRESENT_APIS)
# One name per observed entry point. SW0088 shares several core, OES and EXT implementations.
DRAW_APIS = ("glDrawArrays", "glDrawArraysIndirect", "glDrawArraysInstanced", "glDrawElements",
             "glDrawElementsIndirect", "glDrawElementsInstanced", "glDrawElementsBaseVertexEXT",
             "glDrawElementsInstancedBaseVertexEXT", "glDrawRangeElements",
             "glDrawRangeElementsBaseVertexEXT", "glMultiDrawArraysEXT",
             "glMultiDrawElementsEXT", "glMultiDrawElementsBaseVertexEXT")
CLEAR_APIS = ("glClear", "glBlitFramebuffer", "glClearBufferfv", "glClearBufferiv",
              "glClearBufferuiv", "glClearBufferfi")
GL_APIS = ("glCheckFramebufferStatus", "glCreateProgram", "glProgramBinary", "glUseProgram",
           "glBufferData", "glGenTextures", "glTexSubImage2D", "glBindFramebuffer", "glFramebufferTexture2D",
           "glDrawBuffers", "glFlush", "glFinish", "glGetError", "glViewport", "glReadPixels",
           "glDispatchCompute", *CLEAR_APIS, *DRAW_APIS)


def partition_table(*entries):
    """Use a DOS partition table and one EBR for the two writable FAT16 volumes."""
    table = bytearray(SECTOR)
    for index, (kind, start, size) in enumerate(entries):
        end_chs = bytes.fromhex("feffff")
        struct.pack_into("<B3sB3sII", table, 446 + index * 16, 0, end_chs, kind, end_chs, start, size)
    table[510:] = b"\x55\xaa"
    return table


def card(root):
    """Reconstruct only data available in this update. Leave other sectors empty."""
    ifs, assets = image("64"), image("66")
    if (hashlib.sha256(ifs).hexdigest() !=
            "d8cfde49826b8390c3e664f809a49e74a0fa37e9368ddd6d386c63a2d757ced7"
            or hashlib.sha256(assets).hexdigest() != ASSETS_SHA256):
        raise ValueError("This partition layout requires the original 0088 stage 2 and data volume")
    (root / "assets.fat").write_bytes(assets)
    subprocess.run(["mformat", "-i", "scratch.fat", "-C", "-T", "131072", "-v", "PERSIST", "::"],
                   cwd=root, check=True, timeout=15)
    blank = (root / "scratch.fat").read_bytes()
    mbr = partition_table((1, DATA, len(assets) // SECTOR), (6, 0x30000, 0x20000),
                          (5, 0x50000, 0x22000))
    with (root / "card.img").open("xb") as disk:
        disk.truncate(4 << 30)
        for start, data in ((0, mbr), (DATA, assets), (0x30000, blank),
                            (0x50000, partition_table((6, 0x800, 0x20000))),
                            (0x50800, blank), (STAGE2, ifs)):
            disk.seek(start * SECTOR)
            disk.write(data)


def program_bytes(data):
    """Return only the executable PT_LOAD for passive comparison in the plugin."""
    if data[:6] != b"\x7fELF\x02\x01" or len(data) < 64:
        raise ValueError("Expected an ELF64 little-endian application")
    offset, = struct.unpack_from("<Q", data, 32)
    width, count = struct.unpack_from("<HH", data, 54)
    if width != 56 or offset + width * count > len(data):
        raise ValueError("Invalid program table")
    segments = []
    for pos in range(offset, offset + width * count, width):
        kind, flags, start, _, _, size = struct.unpack_from("<IIQQQQ", data, pos)
        if kind == 1 and flags == 5 and size:
            if size > 4 << 20 or start + size > len(data):
                raise ValueError("Invalid application code segment")
            segments.append(data[start:start + size])
    if len(segments) != 1:
        raise ValueError("Expected one executable code segment")
    return segments[0]


def graphics_sites(region, library):
    """Resolve the public EGL table and the named GL lookups in the pinned SW0088 renderer."""
    origin = 0x10000
    symbol = b"\0eglSwapBuffers\0"
    if region.count(symbol) != 1:
        raise ValueError("Missing or ambiguous SW0088 EGL name")
    key = struct.pack("<Q", origin + region.index(symbol) + 1)
    if region.count(key) != 1:
        raise ValueError("Missing or ambiguous SW0088 EGL table")
    anchor = region.index(key)
    if anchor < 28 * 16 or anchor + 41 * 16 > len(region):
        raise ValueError("Truncated SW0088 EGL table")
    entries = {}
    for pos in range(anchor - 28 * 16, anchor + 41 * 16, 16):
        name, entry = struct.unpack_from("<QQ", region, pos)
        name -= origin
        if not (0 <= name < len(region) and origin <= entry < origin + len(region)):
            raise ValueError("Invalid SW0088 EGL entry")
        label = region[name:name + 64].split(b"\0", 1)[0].decode("ascii")
        if not label.startswith("egl") or label in entries:
            raise ValueError("Invalid SW0088 EGL name")
        entries[label] = entry
    if not entries.keys() >= set(EGL_APIS):
        raise ValueError("Incomplete SW0088 EGL exports")

    # Only observe return values of eglGetProcAddress calls with a fixed GL name.
    # The renderer passes the name in EDI before a direct call.
    lookup = entries["eglGetProcAddress"]
    names = {name.encode(): name for name in GL_APIS}
    for site in re.compile(rb"\xbf(....)\xe8(....)", re.S).finditer(region, *library):
        target = origin + site.end() + struct.unpack("<i", site[2])[0]
        offset = struct.unpack("<I", site[1])[0] - origin
        if target != lookup or not 0 <= offset < len(region):
            continue
        name = names.get(bytes(region[offset:offset + 64]).split(b"\0", 1)[0])
        if name:
            if name in entries:
                raise ValueError(f"Ambiguous SW0088 lookup for {name}")
            entries[name] = origin + site.end()
    # CMP EAX, GL_FRAMEBUFFER_COMPLETE in the renderer, distinct from driver checks.
    check = b"\x3d\xd5\x8c\0\0"
    if not entries.keys() >= set(GL_APIS) or region.count(check, *library) != 1:
        raise ValueError("Incomplete SW0088 graphics observations")
    return [len(EGL_APIS), len(GL_APIS), origin + region.index(check, *library),
            *(entries[name] for name in EGL_APIS + GL_APIS)]


def hmi_references(out, initrd):
    """Reassemble the SW0088 load regions after _adapter has pinned the initrd."""
    labels = []
    for _, first, last in HMI_REGIONS:
        region = bytearray()
        for index in range(first, last + 1):
            start, address, packed, raw = struct.unpack_from("<4I", initrd, 16 + 24 * index)
            if index == first:
                base = address
            if address != base + len(region) or start + packed > len(initrd):
                raise ValueError("Invalid SW0088 program region")
            if index == 41:
                library = (len(region), len(region) + raw)
            if index == 43:
                # The public GLES entry points in 0088 resolve into this load.
                dispatch = (0x10000 + len(region), raw)
            region.extend(decompress_lz4(initrd[start:start + packed], raw))
        out.write(struct.pack("<II", base, len(region)))
        out.write(region)
        if first == 36:
            sites = graphics_sites(region, library)
            for label in HMI_LABELS:
                marker = label.encode("ascii") + b"\0"
                if region.count(marker) != 1:
                    raise ValueError("Ambiguous SW0088 graphics label")
                labels.append((base + region.index(marker), len(marker) - 1))
    out.write(struct.pack("<I", len(labels)))
    for location, size in labels:
        out.write(struct.pack("<II", location, size))
    out.write(struct.pack("<II", *dispatch))
    out.write(struct.pack(f"<{len(sites)}I", *sites))


def observer(root, initrd=None):
    (root / "stage2.fat").write_bytes(stage2())
    with (root / "programs").open("xb") as out:
        for name in PROGRAMS:
            data = subprocess.check_output(["mtype", "-i", "stage2.fat", "::/" + name + ".out"],
                                           cwd=root, timeout=10)
            code = program_bytes(data)
            out.write(struct.pack("<I", len(code)))
            out.write(code)
        if initrd is not None:
            hmi_references(out, initrd)
    flags = (["-dynamiclib", "-Wl,-undefined,dynamic_lookup"] if sys.platform == "darwin"
             else ["-shared"])
    glib = subprocess.check_output(["pkg-config", "--cflags", "glib-2.0"], text=True, timeout=5)
    subprocess.run(["clang", "-fPIC", "-O2", "-fvisibility=hidden", *flags, "-I", EMU,
                    *shlex.split(glib), "-o", "exec.so", TOOLS / "mmi_j285_exec.c"],
                   cwd=root, check=True, timeout=15)


def board(root, paired, *, observe=True, hmi_test=False):
    elf, ram, console = stage1()
    if console != "console=ttyS2,115200n8":
        raise ValueError("Unexpected console in the original stage 1")
    (root / "stage.elf").write_bytes(elf)
    (root / "stage.initrd").write_bytes(ram)
    cores = _adapter(root, elf, ram, apollo=True)
    card(root)
    args = [
        QEMU, "-L", EMU, "-name", "J285-0088-APL", "-no-user-config", "-nodefaults",
        "-machine", "q35", "-accel", "tcg,thread=multi", "-cpu", "max,vendor=GenuineIntel",
        "-smp", "1,maxcpus=8,cores=4,threads=2,sockets=1", *cores, "-m", "2048",
        "-nic", "none", "-display", "none", "-no-reboot", "-monitor", "none",
        "-serial", "null", "-serial", "null", "-serial", "null",
        "-kernel", "high.elf", "-initrd", "stage.initrd", "-append", console,
        "-drive", "if=none,id=img,file=card.img,format=raw,snapshot=on",
        "-device", "apollo-emmc,sd-spec-version=3,capareg=0x157c34b4,addr=1c.0",
        "-device", "emmc,drive=img,x-burst-reads=on",
    ]
    if observe:
        # Only timed runs consume the execution matches and SDHCI trace.
        observer(root, ram if hmi_test else None)
        (root / "events").write_text("sdhci_send_command\nsdhci_adma_transfer_completed\nsdhci_error\n")
        args.extend(["-trace", "events=events,file=trace", "-plugin",
                     "./exec.so,hmi=on" if hmi_test else "./exec.so"])
    for n in range(4):
        channel = f"null,id=apl{n}"
        if n == 0:
            channel = ("socket,id=apl0,path=fpk.sock,logfile=from-j285,logappend=on" if paired
                       else "file,id=apl0,path=from-j285")
        elif n == 2:
            channel = "file,id=apl2,path=console,append=on"
        args.extend(["-chardev", channel, "-device",
                     f"apollo-uart{n},addr=18.{n},chardev=apl{n},multifunction=on,baudbase=6250000"])
    return args


# A bench sampling interval limits level retriggers while the guest services
# the DW controller. This is not a measurement of the physical interrupt line.
DAC_OPTIONS = ("x-audio-addr=0x18", "x-audio-gsi20=on", "x-audio-irq-us=1000")


def require_dac(qemu):
    props = subprocess.check_output([qemu, "-device", "apollo-i2c2,help"], timeout=8, text=True)
    if not all(opt.partition("=")[0] + "=" in props for opt in DAC_OPTIONS):
        raise RuntimeError("The private QEMU lacks the I2C2 audio model. Repeat with --build or omit --dac")


def wire_companion(root, command, *, graphics=False, audio=False, dac=False, live=False,
                   spi_test=False, video_test=False):
    """Keep all peripheral links private to this disposable machine."""
    (root / "samv71.bin").write_bytes(ethernet_firmware((root / "stage.initrd").read_bytes()))
    command[command.index("null,id=apl1")] = (
        "socket,id=apl1,path=eth.sock,server=on,wait=off")
    command.extend([
        "-chardev", "socket,id=sam_usb,path=usb.sock,server=on,wait=off",
        "-device", "apollo-xhci,addr=15.0,msi=on,msix=off,id=us",
        "-device", "sam-usb,chardev=sam_usb,bus=us.0",
    ])
    for index in range(4):
        device = f"apollo-i2c{index},addr=16.{index},multifunction=on"
        if dac and index == 2:
            device += "," + ",".join(DAC_OPTIONS)
        command.extend(["-device", device])
    if audio or dac:
        command.extend(["-audiodev", "none,id=silent", "-device", "apollo-hda,id=sound,addr=0e.0",
                        "-device", "hda-output,bus=sound.0,audiodev=silent"])
    if graphics:
        host = "apollo-host,addr=01.0"
        if spi_test:
            command.extend(["-device", "apollo-spi0,addr=19.0,multifunction=on",
                            "-device", "apollo-spi1,id=spi1,addr=19.1,multifunction=on"])
            host += ",x-spi-test=spi1"
        gpu = "apollo-500,addr=02.0" + (",x-live-frame=on" if live else "")
        if video_test:
            gpu += ",x-scan-each=on"
        command.extend(["-device", host, "-device", gpu,
                        "-device", "intel-iommu,intremap=on,aw-bits=48,x-apollo-igd=on"])


@contextmanager
def ethernet_guest(root, board_process):
    end = time.monotonic() + 8
    while not all((root / name).is_socket() for name in ("eth.sock", "usb.sock")):
        if time.monotonic() >= end or board_process.poll() is not None:
            raise RuntimeError("The isolated J285 UART/USB sockets were not created")
        time.sleep(0.05)
    # Let the PCI firmware finish its USB probe before connecting the companion.
    try:
        board_process.wait(timeout=0.65)
    except subprocess.TimeoutExpired:
        pass
    else:
        raise RuntimeError("The x86 board stopped before USB attachment")
    args = [
        EMU / "qemu-system-arm", "-name", "J285-Ethernet-SAMV71B", "-machine", "samv71-lab",
        "-no-user-config", "-nodefaults", "-accel", "tcg", "-nic", "none", "-display", "none",
        "-icount", "shift=2,align=on,sleep=on",
        "-no-reboot", "-monitor", "none", "-kernel", "samv71.bin",
        "-chardev", "socket,id=sam,path=eth.sock", "-serial", "chardev:sam",
        "-chardev", "socket,id=link,path=usb.sock", "-serial", "chardev:link",
    ]
    with running(args, root, root / "sam.log", capture_stderr=True) as process:
        yield process


def private_directory(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError(f"Expected a private 0700 directory at {path}")


@contextmanager
def publish_sockets(root, viewer, media):
    """Expose only this guest's application sockets for the duration of its run."""
    root = root.absolute()
    viewer = viewer.absolute()
    private_directory(root)
    viewer.mkdir(mode=0o700, exist_ok=True)
    private_directory(viewer)
    names = ["media.sock"] if media else []
    if media and (root / "app.sock").is_socket():
        names.append("app.sock")
    # Publish RUDI last. Its presence tells the viewer when it can load the MMI.
    links = []
    try:
        for name in [*names, "r.sock"]:
            source, link = root / name, viewer / name
            if max(len(os.fsencode(source)), len(os.fsencode(link))) >= 104:
                raise ValueError("Socket path exceeds the macOS AF_UNIX limit")
            info = source.lstat()
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                raise ValueError(f"Missing private MMI socket {name}")
            link.symlink_to(source)
            links.append((link, source))
        yield
    finally:
        for link, source in reversed(links):
            try:
                if link.is_symlink() and link.readlink() == source:
                    link.unlink()
            except FileNotFoundError:
                pass


@contextmanager
def partner(root, *, live=False, media=False, viewer=None):
    """Start another P3853 instance with no forwarding or access to the live viewer."""
    if viewer is not None and not live:
        raise ValueError("Publishing the MMI requires its private live transport")
    full = LOCAL / "backend/full.cpio"
    if not full.is_file():
        raise ValueError("Prepare the MMI full profile first")
    network = "user,id=private,restrict=on"
    if live:
        network += f",hostfwd=unix:{root}/r.sock-10.0.2.15:14713"
    devices = []
    if media:
        from mmi_radio_menu import media_forwarding, prepare_menu

        full = prepare_menu(root, media=True)
        network += media_forwarding(full, root / "media.sock")
        devices = ["-chardev", "ringbuf,id=rsc,size=65536", "-device", "pci-serial,chardev=rsc",
                   "-device", "qemu-xhci,id=xhci",
                   "-drive", "if=none,id=stick,format=raw,readonly=on,file=media.img",
                   "-device", "usb-storage,bus=xhci.0,drive=stick"]
    profile = "usb" if media else "full"
    options = f"mmi_epoch={int(time.time())} mmi_profile={profile} mmi_mode=MMI-Paired"
    args = guest("MMI-Test-J285", 4096, full, options, "-netdev", network,
                 "-device", "virtio-net-device,netdev=private", "-chardev",
                 "socket,id=fpk,path=fpk.sock,server=on,wait=off,logfile=from-ivi,logappend=on",
                 "-serial", "chardev:fpk", *devices)
    with running(args, root, root / "mmi.log") as sender:
        limit = time.monotonic() + 15
        while not (root / "fpk.sock").is_socket():
            if sender.poll() is not None or time.monotonic() >= limit:
                raise RuntimeError("The isolated MMI UART did not start")
            time.sleep(0.1)
        try:
            sender.wait(timeout=3)
        except subprocess.TimeoutExpired:
            with publish_sockets(root, viewer, media) if viewer is not None else nullcontext():
                yield sender
        else:
            raise RuntimeError("The isolated MMI exited at startup")


def completed_reads(trace):
    """Count only data reads for which QEMU reported ADMA completion."""
    # Log completed ADMA reads once per request. Per-sector text output
    # can starve concurrent tasks on a translated four-core guest.
    sectors = set()
    pending = None
    count = 0
    for line in trace:
        match = re.match(r"sdhci_send_command CMD(\d+) ARG\[0x([0-9a-f]+)\]", line)
        if match:
            cmd, arg = int(match[1]), int(match[2], 16)
            pending = None
            if cmd == 17:
                pending = (arg, 1)
            elif cmd == 18 and count:
                pending = (arg, count)
            count = (arg & 0xffff) if cmd == 23 else 0
        elif line.startswith("sdhci_error"):
            pending = None
            count = 0
        elif pending and line.startswith("sdhci_adma_transfer_completed"):
            start_lba, num = pending
            sectors.update(range(start_lba, start_lba + num))
            pending = None
    return sectors


def asset_sectors(root, directory):
    """Pair mtools cluster chains with byte lengths from the pinned FAT12 image."""
    rows = subprocess.check_output(["mshowfat", "-i", "assets.fat", f"::/{directory}/*"],
                                   text=True, cwd=root, timeout=10)
    chains = {}
    for row in rows.splitlines():
        spans = re.findall(r"<(\d+)(?:-(\d+))?>", row)
        if spans:
            name = row.split(" <")[0].split("/")[-1]
            chains[name] = [c for a, b in spans for c in range(int(a), int(b or a) + 1)]
    with (root / "assets.fat").open("rb") as volume:
        header = volume.read(SECTOR)
        sector, cluster, reserved, fats, entries = struct.unpack_from("<HBHBH", header, 11)
        fat_size, = struct.unpack_from("<H", header, 22)
        start = reserved + fats * fat_size + (entries * 32 + sector - 1) // sector
        if sector != SECTOR or not cluster or "." not in chains:
            raise ValueError(f"Missing FAT12 directory for {directory}")
        sizes = {}
        for c in chains.pop("."):
            volume.seek((start + (c - 2) * cluster) * sector)
            data = volume.read(sector * cluster)
            for pos in range(0, len(data), 32):
                # Ignore deleted entries, long names, labels and subdirectories.
                if data[pos] in (0, 0xe5) or data[pos + 11] & 0x18:
                    continue
                first, size = struct.unpack_from("<HI", data, pos + 26)
                sizes[first] = size
    for name, chain in chains.items():
        if name.startswith("."):
            continue
        size = sizes.pop(chain[0], 0)
        if not 0 < size <= len(chain) * cluster * sector:
            raise ValueError(f"Invalid allocation for {directory}/{name}")
        # Exclude unused sectors at the end of the last cluster.
        used = (size + sector - 1) // sector
        yield name, [DATA + start + (chain[i // cluster] - 2) * cluster + i % cluster
                     for i in range(used)]
    if sizes:
        raise ValueError(f"Incomplete FAT12 file list for {directory}")


def assets_read(root):
    """Account for completed reads, including possible filesystem read-ahead."""
    with (root / "trace").open() as trace:
        sectors = completed_reads(trace)
    stage_reads = sum(STAGE2 <= s < STAGE2 + 0x4000 for s in sectors)
    print(f"Stage 2 sectors read   {stage_reads}")
    for directory in ("scenes", "atlases"):
        touched = total = full = covered = expected = 0
        for name, blocks in asset_sectors(root, directory):
            hits = sum(s in sectors for s in blocks)
            total += 1
            touched += hits != 0
            full += hits == len(blocks)
            covered += hits
            expected += len(blocks)
            if hits != len(blocks):
                print(f"Partial coverage      {directory}/{name} {hits}/{len(blocks)} sectors")
        print(f"Sector overlap        {directory} {touched}/{total} files (includes read-ahead)")
        print(f"All sectors read      {directory} {full}/{total} files  {covered}/{expected} sectors")


def discard_consumed(stream, previous, current, chunk):
    """Release complete, consumed APFS extents without truncating an active writer."""
    start = previous // chunk * chunk
    end = current // chunk * chunk
    if start < end and sys.platform == "darwin":
        # Darwin sys/fcntl.h: F_PUNCHHOLE takes an fpunchhole_t. The file
        # retains its offsets, including anything appended during this call.
        fcntl.fcntl(stream, getattr(fcntl, "F_PUNCHHOLE", 99),
                    struct.pack("=IIqq", 0, 0, start, end - start))


class KombiStream:
    """Passively reassemble RSTP channel 1, including counters split across reads."""

    def __init__(self, display_id, on_change=None):
        self.display_id = display_id
        self.on_change = on_change
        self.generation = 0
        self.raw = b""
        self.payload = bytearray()
        self.sequence = -1
        self.reset()

    def reset(self):
        self.generation += 1
        self.ack = False
        self.beats = self.displays = self.changes = 0
        self.counter = -1
        self.last_beat = self.last_status = 0
        self.value = bytes(8)

    def accept(self, kind, body, now):
        if kind == 1 and body == b"\x01\x04":
            self.reset()
        elif kind == 4 and body == b"\x04":
            self.ack = True
        elif self.ack and kind == 2:
            if body[0] != self.counter:
                if body[0] != (self.counter + 1) & 255:
                    self.beats = 0
                self.beats += 1
                self.counter, self.last_beat = body[0], now
        elif self.ack and kind == 3 and body[:2] == bytes((self.display_id, 8)):
            changed = not self.displays or self.value[:3] != body[2:5]
            self.displays += 1
            self.value, self.last_status = body[2:], now
            if changed:
                self.changes += 1
                if self.on_change:
                    self.on_change(self.display())

    def feed(self, data, now):
        frames = (self.raw + data).split(b"\x7e")
        self.raw = frames.pop()
        if len(self.raw) > 520:
            self.raw = b""
        for raw in frames:
            if not raw or len(raw) > 520 or raw.endswith(b"\x7d"):
                continue
            frame = re.sub(rb"\x7d(.)", lambda m: bytes([m[1][0] ^ 0x20]), raw, flags=re.S)
            if frame == b"\x00\xc5\x80\x80\x80\xa7\xaf":
                # The peer restarted RSTP. Sequence numbers can now repeat.
                self.payload.clear()
                self.sequence = -1
                self.reset()
                continue
            if len(frame) < 6 or frame[0] != 16 or frame[2] != 1:
                continue
            if len(frame) != frame[1] + 4:
                self.payload.clear()
                continue
            seq = frame[3]
            if seq == self.sequence:
                continue
            if seq != (self.sequence + 1) & 255:
                self.payload.clear()
            self.sequence = seq
            self.payload.extend(frame[4:-2])
            while len(self.payload) >= 3:
                version, kind, size = self.payload[:3]
                if version != 1 or size != {1: 5, 2: 4, 3: 13, 4: 4}.get(kind):
                    self.payload.clear()
                    break
                if len(self.payload) < size:
                    break
                self.accept(kind, bytes(self.payload[3:size]), now)
                del self.payload[:size]

    @property
    def sync(self):
        return bool(self.value[6] & 2)

    def ready(self, now):
        return (self.ack and self.beats >= 3 and self.sync and
                now - self.last_beat < 12 and now - self.last_status < 4)

    def display(self):
        return {"state": self.value[0], "context": self.value[1],
                "view": self.value[2] >> 4, "focus": self.value[2] & 15}

    def summary(self):
        return {"beats": self.beats, "displays": self.displays, "sync": self.sync,
                "display": self.display() if self.displays else None}


class Link:
    """Track only newly received UART data on a pair of disposable guests."""

    def __init__(self, root, *, live=False, trace=False):
        self.live = live
        self.trace = trace
        self.timeline = []
        self.j285 = KombiStream(2, self.observer("J285") if trace else None)
        self.mmi = KombiStream(3, self.observer("MMI") if trace else None)
        self.channels = ((root / "from-j285", self.j285), (root / "from-ivi", self.mmi))
        self.offset = {path: 0 for path, _ in self.channels}
        self.sampled_at = 0

    def observer(self, side):
        def changed(display):
            self.note((side + " UART sampled  state {state} context {context} "
                       "view {view} focus {focus}").format(**display))
        return changed

    def note(self, message):
        if self.trace:
            self.timeline.append((host_ms(), message))

    def sample(self):
        now = time.monotonic()
        for path, stream in self.channels:
            with path.open("r+b" if self.live else "rb") as log:
                # Bound the read by the size at sampling time. A backlog must
                # not masquerade as fresh heartbeats on subsequent polls.
                end = os.fstat(log.fileno()).st_size
                if end < self.offset[path]:
                    stream.reset()
                    stream.raw, stream.sequence = b"", -1
                    stream.payload.clear()
                    self.offset[path] = 0
                log.seek(self.offset[path])
                while log.tell() < end:
                    chunk = log.read(min(65536, end - log.tell()))
                    if not chunk:
                        break
                    stream.feed(chunk, now)
                if self.live:
                    discard_consumed(log, self.offset[path], log.tell(), 2 << 20)
                self.offset[path] = log.tell()
                if not self.sampled_at or now - self.sampled_at >= 4:
                    # The first drain, or a drain after a stall, may be old.
                    # Require new counters and statuses before claiming sync.
                    stream.last_beat = stream.last_status = -float("inf")
        self.sampled_at = now
        return self.j285.ready(now) and self.mmi.ready(now)


def report_selection(name, selection):
    if selection:
        print(f"{name:20}  state {selection['state']}  context {selection['context']}  "
              f"view {selection['view']}  focus {selection['focus']}")


def link_report(link, graphics):
    """Use timestamps sampled during the run, including for a timed test."""
    j285, mmi, now = link.j285, link.mmi, link.sampled_at
    print(f"KombiSync init ACK    J285 {int(j285.ack)}  MMI {int(mmi.ack)}")
    print(f"Heartbeat counters    J285 {j285.beats}  MMI {mmi.beats}")
    print(f"DisplayStatus         J285 {j285.displays}  MMI {mmi.displays}")
    print(f"Protocol sync flags   J285 {int(j285.sync)}  MMI {int(mmi.sync)}")
    for name, stream in (("MMI UART status", mmi), ("J285 UART status", j285)):
        report_selection(name, stream.summary()["display"])
    if graphics:
        return j285.ready(now) and mmi.ready(now)
    return (j285.ack and mmi.ack and min(j285.beats, mmi.beats) >= 3 and
            now - min(j285.last_beat, mmi.last_beat) < 12 and now - mmi.last_status < 4)


DISPLAY_FAILURES = ("init of displayinit failed", "dint_create_context: context or config is NULL")


class DisplayLog:
    """Keep firmware diagnostics across console rotation, independently of UART sync."""

    def __init__(self):
        self.offset = 0
        self.tail = b""
        self.rejected, self.unlisted = set(), set()
        self.health = {}
        self.feed("")

    def sample(self, console):
        with console.open("r+b") as stream:
            end = os.fstat(stream.fileno()).st_size
            if end < self.offset:
                self.offset, self.tail = 0, b""
            stream.seek(self.offset)
            data = stream.read(end - self.offset)
            discard_consumed(stream, self.offset, stream.tell(), 8 << 20)
            self.offset = stream.tell()
        if data:
            complete, _, tail = (self.tail + data).rpartition(b"\n")
            self.tail = tail[-8192:]
            if complete:
                self.feed(complete.decode(errors="replace"))
        return self.health

    def feed(self, log):
        # Publish a new snapshot each time. The HTTP server may still be
        # serializing the previous one on another thread.
        h = self.health.copy()
        read = re.search(r"sifsloader: Throughput \(raw\)\s*:\s*(\d{1,10}) \[Byte\] / (\d{1,10}) \[ms\]", log)
        esel = re.search(r"\bEsel version: (\d+\.\d+_\d+)\b", log)
        h["stageRead"] = h.get("stageRead") or ({"bytes": int(read[1]), "ms": int(read[2])} if read else None)
        h["x86EselVersion"] = h.get("x86EselVersion") or (esel[1] if esel else None)
        h["renderer"] = bool(h["x86EselVersion"])  # Legacy flag for the banner only.
        self.rejected.update(re.findall(r"CSecureFileLoader::verifyFileData\('([^'\r\n]+)'\) failed: Wrong hash!", log))
        self.unlisted.update(re.findall(r"CSecureFileLoader::loadFileData\('([^'\r\n]+)'\): Filename not in hash list", log))
        h["rejectedFiles"], h["unlistedFiles"] = len(self.rejected), len(self.unlisted)
        for key, pattern in (
            ("stopped", r"Task '(gtf2\.[A-Za-z0-9_]+)' failed with exception"),
            ("exceptions", r"Task (gtf2\.[A-Za-z0-9_]+) encountered an exception"),
            ("sceneErrors", r"CAssetManager::read\(/data/scenes/([\w.-]{1,80}\.iaa)\) failed"),
            ("missingAlive", r"Alive response from '([A-Za-z0-9_.-]{1,64})' missing"),
        ):
            h[key] = sorted(set(h.get(key, ())).union(re.findall(pattern, log)))
        # A short notification can precede a task failure or occur on its own.
        h["exceptions"] = sorted(set(h["exceptions"]).union(h["stopped"]))
        for key, text in (
            ("display", "dint_init successful"), ("displayInitFailed", DISPLAY_FAILURES[0]),
            ("contextFailed", DISPLAY_FAILURES[1]), ("hmiTimeout", "'hmi' failed to start-up"),
            ("hmiRuntimeTimeout", "'HMI' timeout"),
            ("audioTimeout", "'audio_player' failed to start-up"), ("pcmOpenFailed", "Can't open the PCM device"),
        ):
            h[key] = h.get(key, False) or text in log
        for key, text in (
            ("hucLoadErrors", "Failed to complete HuC uCode load with ret "),
            ("gucLoadErrors", "GuC fw load failed, err "), ("resetRequests", "Requesting reset: ComponentId"),
            ("speedMisses", "not able to retrieve speed value from events queue"),
            ("shaderErrors", "shader creation failed"), ("linkErrors", "program link error"),
            ("pllMismatches", "pll hw state mismatch"), ("vblankTimeouts", "atomic vblank timeout"),
            ("atomicUpdateWarnings", "Atomic update failure on pipe"),
            ("missingLatencies", "latency not provided"),
        ):
            h[key] = h.get(key, 0) + log.count(text)
        actions = re.findall(r"GuC: host2guc action 0x[0-9a-fA-F]+ failed\.", log)
        h["gucActionErrors"] = h.get("gucActionErrors", 0) + len(actions)
        self.health = h
        return h


def display_health(log):
    return DisplayLog().feed(log)


def report_health(health):
    read = health.get("stageRead")
    if read and read["ms"]:
        speed = read["bytes"] / (1000 * read["ms"])
        print(f"eMMC stage 2          {read['bytes']} bytes in {read['ms']} ms  {speed:.2f} MB/s (guest)")
    if exceptions := health.get("exceptions") or health.get("stopped"):
        print("Graphics exceptions   " + ", ".join(exceptions))
    if health.get("x86EselVersion"):
        print(f"J285 ESEL x86         {health['x86EselVersion']} (version banner)")
    if health.get("displayInitFailed") or health.get("contextFailed"):
        print("Graphics startup      display or context creation failed")
    if health.get("shaderErrors"):
        print(f"Shader creation       {health['shaderErrors']} errors")
    if health.get("sceneErrors"):
        print("Scene read errors     " + ", ".join(health["sceneErrors"]))
    if "hucLoadErrors" in health:
        print(f"i915 error messages   HuC load {health['hucLoadErrors']}  GuC load {health['gucLoadErrors']}  "
              f"GuC action {health['gucActionErrors']}")
    if health.get("hmiTimeout"):
        print("Native HMI            startup timeout")
    if health.get("hmiRuntimeTimeout"):
        print("Native HMI            runtime timeout")
    if health.get("pcmOpenFailed"):
        print("Native audio          PCM open failed")
    if health.get("audioTimeout"):
        print("Native audio          startup timeout")
    if health.get("missingAlive"):
        print("Missing alive replies", ", ".join(health["missingAlive"]))
    if "rejectedFiles" in health:
        print(f"File verification     {health['rejectedFiles']} distinct files with mismatched hashes")
    if "unlistedFiles" in health:
        print(f"Resource lookup       {health['unlistedFiles']} distinct names absent from the file list")
    if health.get("resetRequests"):
        print(f"Reset requests        {health['resetRequests']} during startup")
    if health.get("speedMisses"):
        print(f"Native speed          {health['speedMisses']} missing speed events during startup")
    if health:
        print(f"Graphics log          {health['linkErrors']} program link errors, "
              f"{health['vblankTimeouts']} vblank timeouts, {health['missingLatencies']} missing latencies")
    if health.get("atomicUpdateWarnings"):
        print(f"Display timing        {health['atomicUpdateWarnings']} updates crossed a vblank boundary")
    if "pllMismatches" in health:
        print(f"Display clock         {health['pllMismatches']} PLL state mismatches")


SCAN = struct.Struct("<11I")
SCAN_V2 = struct.Struct("<12I")
MODES = ("off", "unsupported", "unmapped", "uniform", "pixels")


def display_sample(root):
    """Observe the private QEMU display device, independently of UART traffic."""
    try:
        with (root / "scan.state").open("rb") as stream:
            data = stream.read(SCAN_V2.size + 1)
    except FileNotFoundError:
        return None
    if len(data) == SCAN.size and data[:4] == b"\x01\0\0\0":
        *fields, end = SCAN.unpack(data)
        extra = {}
    elif len(data) == SCAN_V2.size and data[:4] == b"\x02\0\0\0":
        *fields, mask, end = SCAN_V2.unpack(data)
        if mask >> 14:
            return None
        extra = {"planeEnables": [
            "ABC"[bit // 5] + ("cursor" if bit % 5 == 0 else str(bit % 5))
            for bit in range(14) if mask & (1 << bit)
        ]}
    else:
        return None
    _, frame, mode, color, different, jobs, blocked, empty, direct, indirect = fields
    if (frame != end or mode >= len(MODES) or color > 0xffffff or
            different >= 1920 * 720 or blocked > 15 or bool(different) != (MODES[mode] == "pixels")):
        return None
    return {"frame": frame, "mode": MODES[mode], "rgb": color if mode >= 3 else None,
            "different": different, "completed": jobs, "blockedMask": blocked, "empty": empty,
            "direct": direct, "indirect": indirect, **extra}


def report_gpu(sample):
    if sample:
        color = f" RGB #{sample['rgb']:06x}" if sample.get("rgb") is not None else ""
        print(f"Primary sample        {sample['frame']}  {sample['mode']}{color}  "
              f"different pixels {sample['different']}")
        if "planeEnables" in sample:
            print("Plane enable history ", ", ".join(sample["planeEnables"]) or "none")
        print(f"GPU command stream    contexts {sample['completed']}  blocked mask {sample['blockedMask']:#x}  "
              f"empty draws {sample['empty']}  direct {sample['direct']}  indirect {sample['indirect']}")


def audio_sample(root, window=2048):
    """Last SSP0 checkpoint, counted only on guest acknowledgement."""
    with (root / "qemu.log").open("rb") as stream:
        stream.seek(max(0, os.fstat(stream.fileno()).st_size - window))
        checkpoints = re.findall(rb"^APL SSP0 periods (\d+) ack (\d+)\n", stream.read(window), re.M)
    if checkpoints:
        periods, acks = map(int, checkpoints[-1])
        return {"periods": periods, "acks": acks}


def report_audio(sample):
    if sample:
        print(f"SSP0 silent clock     {sample['periods']} periods  {sample['acks']} acknowledged")


def report_spi(host):
    # Early lab runs have peer counters but no profile banner. Peer and
    # controller checkpoints are periodic and are not simultaneous totals.
    profiles = re.findall(r"^KSS bench profile=([a-z0-9_-]+)\b", host, re.M)
    counters = re.findall(r"^KSS bench rx=(\d+) bad=(\d+) ack=(\d+) duplicate=(\d+)\b", host, re.M)
    accepted = re.findall(r"^KSS bench accepted=([a-z0-9_-]+)\b", host, re.M)
    profile = profiles[-1] if profiles else "unreported"
    if counters or accepted or (profiles and profile != "off"):
        print(f"SPI1 peer             simulated KSS, profile {profile}")
        if counters:
            received, bad, acks, duplicates = counters[-1]
            print(f"KSS RX checkpoint     {received} received  {bad} bad  {acks} ack  {duplicates} duplicates")
        if accepted:
            print(f"KSS bench             last accepted step {accepted[-1]}")
    else:
        print("SPI1 peer             GPIO stimulus only, idle-high MISO, no KSS attached")
    samples = re.findall(r"^APL SPI1 requests (\d+) sequences (\d+) bytes (\d+) overruns (\d+)$",
                         host, re.M)
    if not samples:
        print("SPI1 test             no transfers observed")
        return False
    requests, sequences, total, overruns = map(int, samples[-1])
    print(f"SPI1 TX checkpoint    {sequences}/{requests} complete (4 x 32 + 1)  "
          f"{total} bytes  {overruns} overruns")
    return 0 < sequences <= requests and total >= sequences * 129 and not overruns


def report_video(host):
    """Report the last complete checkpoint, not an extrapolation to shutdown."""
    names = ("ticks", "missed", "reads", "lit", "nonuniform", "changes", "arms", "latches",
             "switches", "aperture", "errors", "null", "rcs", "vcs", "bcs", "vecs")
    history = ("words", "invalid", "ignored", "pending", "resets", "recovered",
               "emptyrings", "blits", "stores")
    last = next((line for line in reversed(host.splitlines(keepends=True))
                 if line.startswith("APL scan ") and line.endswith("\n")), "")
    if " words=" in last:
        names += history
    if " vblank=" in last:
        names += ("vblank", "vack", "flipirq", "fack")
        if " vmerged=" in last:
            names += ("vmerged", "fmerged", "iir")
    pattern = r"^APL scan " + " ".join(name + r"=(\d{1,10})" for name in names) + "\n"
    row = re.fullmatch(pattern, last)
    if not row:
        raise RuntimeError("No complete video checkpoint. Check display startup and rebuild with --build")
    p = dict(zip(names, map(int, row.groups())))
    if not (0 < p["reads"] <= p["ticks"] and 0 <= p["nonuniform"] <= p["lit"] <= p["reads"]
            and p["changes"] < p["reads"] and p["switches"] <= p["latches"] <= p["arms"]
            and p["errors"] <= p["aperture"] and max(p.values()) < 1 << 32):
        raise RuntimeError("Invalid or unreadable primary plane checkpoint")
    print(f"Native A1 checkpoint  {p['reads']}/{p['ticks']} readable  {p['missed']} skipped refreshes")
    if p["reads"] < p["ticks"]:
        print(f"A1 coverage gap       {p['ticks'] - p['reads']} unreadable, contents unknown")
    print(f"RGB samples           {p['lit']} nonblack  {p['nonuniform']} nonuniform  {p['changes']} changes")
    print(f"Primary surface       {p['arms']} writes  {p['latches']} latched  {p['switches']} switches")
    print(f"CPU aperture          {p['aperture']} writes  {p['errors']} errors")
    print(f"Gen9 contexts         RCS {p['rcs']}  VCS {p['vcs']}  BCS {p['bcs']}  VECS {p['vecs']}")
    print(f"Gen9 null pattern     {p['null']} matching primitives")
    if "words" in p:
        if (p["pending"] + p["ignored"] + p["invalid"] > p["words"] // 4 or
                p["recovered"] > min(p["pending"], p["resets"] * 4) or p["blits"] > p["pending"]):
            raise RuntimeError("Inconsistent GPU submission history")
        print(f"Gen9 ELSP             {p['words']} words  {p['invalid']} invalid  {p['ignored']} ignored")
        if p["words"]:
            first = next(int(r[1]) for r in re.finditer(pattern, host, re.M)
                         if int(r[1 + names.index("words")]) == p["words"])
            print(f"ELSP timing           final word count already observed at refresh {first} of {p['ticks']}")
        print(f"Gen9 history          {p['pending']} blocked submissions  {p['resets']} reset writes  "
              f"{p['recovered']} blocks cleared")
        print(f"Gen9 operations       {p['emptyrings']} empty rings  {p['blits']} BLT commands  "
              f"{p['stores']} command stores")
    else:
        print("Gen9 history          unavailable on this build")
    if "vblank" in p:
        if not (p["vack"] <= p["vblank"] <= p["ticks"] and p["fack"] <= p["flipirq"] <= p["latches"]):
            raise RuntimeError("Inconsistent pipe A interrupt history")
        print(f"Pipe A IRQ flags      vblank {p['vack']}/{p['vblank']}  flip {p['fack']}/{p['flipirq']} "
              " cleared/raised")
        if "iir" in p:
            if (p["iir"] & ~9 or
                    p["vblank"] != p["vack"] + p["vmerged"] + (p["iir"] & 1) or
                    p["flipirq"] != p["fack"] + p["fmerged"] + ((p["iir"] >> 3) & 1)):
                raise RuntimeError("Unaccounted pipe A interrupt flags")
            print(f"Pipe A IRQ merged     vblank {p['vmerged']}  flip {p['fmerged']}  pending bits {p['iir']:#x}")
    if p["ticks"] < 60:
        raise RuntimeError("Insufficient video observation, no full checkpoint")
    if not p["lit"]:
        print("Native video          all readable samples black")
    elif not p["nonuniform"]:
        print("Native video          solid colors only")
    else:
        print("Native video          visible detail, content unverified")


def peripheral_report(root, log, graphics, spi_test=False, video_test=False):
    sam = (root / "sam.log").read_text(errors="replace")
    usb = [int(n) for n in re.findall(r"^SAM USB OUT (\d+)$", sam, re.M)]
    tx = [int(n) for n in re.findall(r"^SAM GMAC TX (\d+)$", sam, re.M)]
    print(f"SAMV71B USB OUT       {len(usb)} transfers  {sum(usb)} bytes")
    print(f"SAMV71B GMAC TX       {len(tx)} frames  {sum(tx)} bytes  isolated sink")
    network = "eem.host.fn.mcci.com#0" in log and "VLAN0 Init()" in log
    print("EEM / VLAN0          ", "initialized" if network else "unconfirmed")
    # Each video sample adds one line between audio checkpoints.
    report_audio(audio_sample(root, 65536 if video_test else 2048))
    if graphics:
        host = (root / "qemu.log").read_text(errors="replace")
        spi_ok = not spi_test or report_spi(host)
        health = display_health(log)
        driver = "Initialized i915" in log and health["display"]
        sample = display_sample(root)
        mapped = sample is not None and sample["mode"] in {"pixels", "uniform"}
        print("i915 / displayinit   ", "initialized" if driver else "unconfirmed")
        layouts = dict.fromkeys(re.findall(r"^APL display 1920x720 (linear|X-tiled) XRGB8888$", host, re.M))
        if layouts:
            print(f"Primary formats seen  1920x720  {', '.join(layouts)} XRGB8888")
        frame = root / "primary.bgrx"
        if frame.is_file() and frame.stat().st_size == 1920 * 720 * 4:
            print("Display               nonuniform pixels observed, content unverified")
        elif mapped:
            print(f"Display               last sample {sample['mode']}")
        elif sample:
            print(f"Display               last sample {sample['mode']}, no current pixels")
        else:
            print("Display               no scanout observed")
        print(f"GPU hangs             {log.count('GPU HANG')}")
        report_gpu(sample)
        report_health(health)
        if video_test:
            report_video(host)
        if (not (driver and mapped and spi_ok and health["x86EselVersion"]) or
                health["displayInitFailed"] or health["contextFailed"] or
                health["stopped"] or "GPU HANG" in log):
            return False
    else:
        print("Display               graphics device disabled")
    return network and bool(usb and tx)


def graphics_activity(lines, start):
    """Keep unknown bindings distinct from observed APIs with no entries."""
    names = EGL_APIS + GL_APIS
    counts, timeline, unknown, fbo = {}, [], {}, None
    for line in lines:
        if line.startswith("api "):
            index, known, hits, when, last = map(int, line.split()[1:])
            if not 0 <= index < len(names) or known not in (0, 1) or names[index] in counts:
                raise RuntimeError("Invalid graphics API record")
            if (hits < 0 or bool(when) != bool(hits) or (hits and when < start) or
                    last < when or (hits < 2 and last != when)):
                raise RuntimeError("Inconsistent graphics API execution count")
            name = names[index]
            counts[name] = hits if known else None
            if not known:
                unknown[name] = hits
            elif hits:
                timeline.append((when, f"{name}  (first of {hits})"))
                if last > when:
                    timeline.append((last, f"{name}  (last of {hits})"))
        elif line.startswith("fbo "):
            if fbo is not None:
                raise RuntimeError("Duplicate framebuffer observation")
            fbo = tuple(map(int, line.split()[1:]))
    if len(counts) != len(names) or fbo is None:
        raise RuntimeError("Incomplete graphics API profile")
    checks, complete, when, unreadable = fbo
    if (not 0 <= complete <= checks or not 0 <= unreadable <= checks - complete or
            bool(checks) != bool(when) or (checks and when < start)):
        raise RuntimeError("Invalid framebuffer observation")
    print(f"Graphics API probe    {len(names) - len(unknown)}/{len(names)} listed entry points identified, "
          "counts include calls that may fail")
    for name, hits in unknown.items():
        print(f"Binding unconfirmed   {name}  ({hits} unassigned callback hits)")
    if checks:
        timeline.append((when, f"ESEL framebuffer comparison  ({complete}/{checks} GL_FRAMEBUFFER_COMPLETE, "
                                f"{unreadable} unreadable)"))
    else:
        print("ESEL framebuffer      no completeness check observed")
    for label, group in (("GL geometry draws", DRAW_APIS), ("GL clear / blit", CLEAR_APIS),
                         ("GL compute", ("glDispatchCompute",)),
                         ("EGL present / copy", PRESENT_APIS)):
        hits = sum(counts[name] or 0 for name in group)
        coverage = sum(counts[name] is not None for name in group)
        result = f"{hits} entries observed" if coverage == len(group) else f"incomplete ({hits} confirmed)"
        print(f"{label:20}  {result}  {coverage}/{len(group)} identified")
    return timeline


def host_ms():
    """Same clock as the TCG plugin, independent of buffered guest log timestamps."""
    return time.clock_gettime_ns(time.CLOCK_MONOTONIC) // 1_000_000


def report_activity(lines, log, timeout_seen, link_events=()):
    """Keep host execution samples separate from the guest's buffered log clock."""
    starts = [int(line[8:]) for line in lines if line.startswith("profile ")]
    totals, samples, labels = {}, [[] for _ in HMI_REGIONS], {}
    for line in lines:
        if line.startswith("label "):
            _, index, value = line.split()
            i = int(index)
            if not 0 <= i < len(HMI_LABELS) or i in labels:
                raise RuntimeError("Invalid graphics label record")
            labels[i] = int(value)
        elif line.startswith(("sample ", "total ")):
            kind, index, value = line.split()
            i = int(index)
            if not 0 <= i < len(samples) or i in totals or int(value) < 0:
                raise RuntimeError("Invalid stage 1 execution record")
            if kind == "sample":
                samples[i].append(int(value))
            else:
                totals[i] = int(value)
    if len(starts) != 1 or len(totals) != len(samples):
        raise RuntimeError("Incomplete stage 1 execution probe")
    start = starts[0]
    print("Stage 1 activity      block entries with 24 matching instruction bytes (host clock)")
    for i, (name, _, _) in enumerate(HMI_REGIONS):
        times = samples[i]
        if bool(times) != bool(totals[i]) or len(times) > totals[i] or (times and min(times) < start):
            raise RuntimeError("Inconsistent stage 1 execution samples")
        window = (f"samples {(min(times) - start) / 1000:.3f}..{(max(times) - start) / 1000:.3f} s"
                  if times else "unconfirmed")
        if timeout_seen is not None:
            later = "yes" if times and max(times) > timeout_seen else "not observed"
            window += f"  after HMI timeout log: {later}"
        print(f"{name:20}  {totals[i]} entries  {window}")
    timeline = graphics_activity(lines, start)
    timeline.extend(link_events)
    timeline.extend((when, "label read  " + HMI_LABELS[i]) for i, when in labels.items())
    if timeout_seen is not None:
        timeline.append((timeout_seen, "HMI timeout log seen"))
    print("GTF2 label reads      full address ranges, cumulative over all CPUs, no call or frame inference")
    for when, event in sorted(timeline, key=lambda item: item[0]):
        if when < start:
            raise RuntimeError("Invalid graphics label timestamp")
        print(f"Host observation      {(when - start) / 1000:7.3f} s  {event}")
    if not labels:
        print("Host observation      no complete label reads")
    seen = {HMI_LABELS[i] for i in labels}
    for label, marker in (("wait", "waiting for start_hmi()"), ("start", "start_hmi(%d)"),
                          ("main loop", "starting main loop..."), ("prepare end", "first frame prepare end: %ldms")):
        print(f"GTF2 {label:15}  label read {'observed' if marker in seen else 'not observed'}")
    events = []
    for label, marker in (
        ("GTF2 event", r"gtf2\s+eventq_APP\b"), ("PCM open failed", r"audio_player.*Can't open the PCM device"),
        ("audio timeout", r"gss_ipc.*'audio_player' failed to start-up"),
        ("reset request", r"gss_ipc.*Requesting reset: ComponentId"),
        ("HMI timeout", r"gss_ipc.*'hmi' failed to start-up"),
    ):
        times = re.findall(r"(\d\d:\d\d:\d\d\.\d{3})[ \t]+" + marker, log)
        if times:
            events.append((min(times), label))
    for timestamp, label in sorted(events):
        print(f"Guest log             {timestamp}  {label}")


def report(root, link, *, graphics=False, spi_test=False, video_test=False,
           hmi_test=False, timeout_seen=None):
    log = (root / "console").read_text(errors="ignore")
    matches = [set() for _ in PROGRAMS]
    mask = 0
    lines = (root / "matches").read_text().splitlines()
    for line in lines:
        if line.startswith("boot "):
            mask = int(line.split()[1])
        elif re.fullmatch(r"[0-7] \d+", line):
            index, offset = map(int, line.split())
            matches[index].add(offset)
    cores = [str(n) for n in range(8) if mask & (1 << n)]
    kernel = re.search(r"INTEGRITY v[\d.]+-AP-r\d+", log)
    print("Loader CPUs          ", ", ".join(cores) or "not observed")
    print("Kernel               ", kernel[0] if kernel else "not observed")
    assets_read(root)
    verified = 0
    for name in EXPECTED:
        hits = len(matches[PROGRAMS.index(name)])
        loaded = f"Download File: /bin/{name}.out" in log and f"Failed to execute '/bin/{name}.out'" not in log
        # A few shared runtime blocks can appear even on a board without IFS.
        active = loaded and hits >= 10
        verified += active
        print(f"{name:28} {'executed' if active else 'unconfirmed':11}  {hits} distinct PCs matched")
    for service in ("drm_display_server_as", "gtf2", "ip46_server"):
        if f"starting AS '{service}'" in log:
            print("Startup observed     ", service)
    if hmi_test:
        report_activity(lines, log, timeout_seen, link.timeline if link else ())
    peripherals = peripheral_report(root, log, graphics, spi_test, video_test)
    if "eMMC info crc mismatch" in log:
        print("Storage               incomplete eMMC metadata in update-only model")
    timeout = log.count("Timed out trying to get TCP/IP client connection")
    if timeout:
        print(f"Resource Manager      {timeout} TCP/IP client timeouts")
    if "Error: opening socket: Network is down" in log:
        print("KombiSync             local socket unavailable (Network is down)")
    version = re.search(r"rstp: rstp: Version (\d+\.\d+\.\d+)", log)
    print("RSTP                 ", version[1] if version else "not observed")
    print("J285 UART0 TX        ", (root / "from-j285").stat().st_size, "bytes")
    connected = True
    if link:
        mmi = (root / "mmi.log").read_text(errors="ignore")
        print("MMI UART TX          ", (root / "from-ivi").stat().st_size, "bytes")
        for marker in ("Native broker connected through local Unix sockets", "IVI KombiSync AS_RUNNING",
                       "IVI KombiSync accepted HMI client"):
            if marker in mmi:
                print(marker)
        connected = link_report(link, graphics)
    if not (mask == 0x55 and kernel and version and verified == len(EXPECTED)):
        raise RuntimeError("Incomplete boot, check stage 2 access and CPU timing")
    if not peripherals:
        raise RuntimeError("Incomplete peripheral initialization")
    if not connected:
        raise RuntimeError("Native heartbeat or requested display synchronization missing")


class StageUnavailable(RuntimeError):
    """The original loader did not complete on this snapshot."""


GRAPHICS_CRASH = re.compile(rb"Task 'gtf2\.[A-Za-z0-9_]+' failed with exception")
BAD_DISPLAY = tuple(text.encode() for text in DISPLAY_FAILURES)


def display_starting(root, process):
    """Detect an early graphics crash before the guest starts its serial services."""
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline and process.poll() is None:
        log = (root / "console").read_bytes()
        if GRAPHICS_CRASH.search(log) or any(error in log for error in BAD_DISPLAY):
            return False
        if b"dint_init successful" in log and b"Esel version:" in log:
            break
        time.sleep(0.05)
    # Full readiness still requires both peers and a live scanout.
    return process.poll() is None


def load_stage(root, board_process):
    """Wait for the guest's own loader. Each failure discards the whole instance."""
    deadline = time.monotonic() + 10
    while board_process.poll() is None and time.monotonic() < deadline:
        console = root / "console"
        if console.is_file():
            log = console.read_bytes()
            if (b"Failed to load image STAGE2" in log or
                    b"ivfs_server.ifsloader encountered an exception" in log):
                return False
            if b"sifsloader: Throughput (effct)" in log:
                return True
        time.sleep(0.05)
    if board_process.poll() is not None:
        raise RuntimeError(f"J285 exited before stage 2 (exit {board_process.returncode})")
    raise RuntimeError("No stage 2 result from J285")


def set_chaining(root, enabled):
    """Request a TCG logging mode through the disposable VM's private monitor."""
    path = root / "tcg.sock"
    command = {"execute": "human-monitor-command",
               "arguments": {"command-line": "log none" if enabled else "log nochain"}}
    with socket.socket(socket.AF_UNIX) as control:
        control.settimeout(1)
        control.connect(str(path))
        with control.makefile("rb") as stream:
            if "QMP" not in json.loads(stream.readline(8192)):
                raise ValueError("Missing QMP greeting")
            for seq, request in enumerate(({"execute": "qmp_capabilities"}, command)):
                control.sendall(json.dumps({"id": seq, **request}).encode() + b"\n")
                for _ in range(8):
                    reply = json.loads(stream.readline(8192))
                    if reply.get("id") == seq:
                        if reply.get("return") not in ({}, ""):
                            raise ValueError("QEMU rejected the TCG log setting")
                        break
                else:
                    raise ValueError("Missing QMP reply")
    if enabled:
        path.unlink(missing_ok=True)


@contextmanager
def boot(root, command, graphics, listener=None, *, interactive=False):
    # The graphics application can still stop before display initialization.
    # Keep stock validation intact and use a new snapshot each time.
    limit = 12 if graphics else 2
    pace = interactive and graphics
    for attempt in range(1, limit + 1):
        if listener:
            listener.progress("storage", attempt=attempt, limit=limit)
        for name in ("console", "matches", "trace", "from-j285", "eth.sock", "usb.sock",
                     "primary.bgrx", "scan.state", "tcg.sock"):
            (root / name).unlink(missing_ok=True)
        if attempt > 1 and (root / "from-ivi").exists():
            # The IVI keeps its append-only descriptor across J285 restarts.
            # Old ACKs and counters must not be timestamped as new traffic.
            os.truncate(root / "from-ivi", 0)
        # Match the interactive startup in the control test only. The video
        # and HMI observation profiles keep their original translation flags.
        launch = list(command)
        if pace:
            launch.extend(["-qmp", "unix:tcg.sock,server=on,wait=off"])
        if pace and attempt % 3 == 0:
            launch.extend(["-d", "nochain"])
            print("J285 retry            TCG without chaining from cold start", flush=True)
        with running(launch, root, root / "qemu.log", capture_stderr=True) as process:
            try:
                loaded = load_stage(root, process)
            except RuntimeError as error:
                if not interactive or attempt == limit:
                    raise
                print(f"J285 retry            {error}", flush=True)
                continue
            if not loaded:
                print(f"Stage 2 load failure  attempt {attempt}/{limit}", flush=True)
                continue
            print(f"Stage 2 loaded        attempt {attempt}/{limit}", flush=True)
            if pace:
                try:
                    set_chaining(root, False)
                except (OSError, ValueError) as error:
                    print(f"J285 retry            QMP unavailable, using default timing: {error}", flush=True)
                    pace = False
                    continue
            if listener:
                listener.progress("companion")
            with ethernet_guest(root, process) as companion:
                # Keep the IVI running across cold starts of the two J285 chips.
                if graphics and not display_starting(root, process):
                    log = (root / "console").read_bytes()
                    failed = any(error in log for error in BAD_DISPLAY)
                    reason = "display init failed" if failed else "gtf2 stopped"
                    print(f"{reason:21} attempt {attempt}/{limit}", flush=True)
                    continue
                if pace:
                    try:
                        set_chaining(root, True)
                    except (OSError, ValueError) as error:
                        print(f"J285 retry            could not restore chaining: {error}", flush=True)
                        pace = False
                        continue
                    print("J285 graphics         QEMU accepted default TCG logging after display check", flush=True)
                yield process, companion
            return
    raise StageUnavailable("J285 unavailable after cold starts")


def frame_advanced(previous, current):
    """Distinguish a 32-bit counter rollover from a stopped or restarted pipe."""
    return previous is not None and 0 < (current - previous) % (1 << 32) < (1 << 31)


class Scanout:
    """Require a fresh increment after a reset and expire stalled readings."""

    def __init__(self, *, hmi_test=False):
        self.last_frame = self.changed = None
        self.hmi_test = hmi_test
        self.timeout_seen = None

    def sample(self, root, console=None):
        if self.hmi_test and self.timeout_seen is None:
            if console is None:
                console = (root / "console").read_bytes()
            if b"'hmi' failed to start-up" in console:
                # Use the plugin clock after the buffered line arrived on the host.
                self.timeout_seen = host_ms()
        return self.observe(display_sample(root))

    def fresh(self):
        return self.changed is not None and time.monotonic() - self.changed <= 2.5

    def observe(self, gpu):
        if not gpu:
            return None
        if gpu["mode"] == "off":
            self.last_frame = self.changed = None
            return gpu
        if gpu["frame"] != self.last_frame:
            self.changed = time.monotonic() if frame_advanced(self.last_frame, gpu["frame"]) else None
            self.last_frame = gpu["frame"]
        return gpu if self.fresh() else None


def wait_for_pair(root, link, processes, cutoff, *, live=False, scanout=None):
    """Observe two fresh frames while both serial peers are synchronized."""
    first_frame = None
    grace = live
    while True:
        if any(p.poll() is not None for p in processes):
            raise RuntimeError("One of the three guests exited during initialization")
        ready = link.sample()
        console = (root / "console").read_bytes()
        if GRAPHICS_CRASH.search(console):
            print("J285 initialization   gtf2 stopped during startup", flush=True)
            return False
        if any(error in console for error in BAD_DISPLAY):
            print("J285 initialization   display or context creation failed", flush=True)
            return False
        sample = scanout.sample(root, console) if scanout else display_sample(root)
        if b"dint_init successful" in console and b"Esel version:" in console:
            mapped = sample and sample["mode"] in {"uniform", "pixels"}
            now = time.monotonic()
            # A slow cold start can reach its third heartbeat just as the
            # window closes. Allow one more heartbeat window for live peers.
            if (grace and mapped and cutoff - now < 1 and
                    all(p.ack and p.beats and now - p.last_beat < 12
                        for p in (link.j285, link.mmi))):
                cutoff += 12
                grace = False
                print("J285 initialization   both peers active, extending sync wait by 12s", flush=True)
            if ready and mapped:
                if frame_advanced(first_frame, sample["frame"]):
                    return True
                first_frame = sample["frame"]
            else:
                first_frame = None
        else:
            first_frame = None
        remaining = cutoff - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.25, remaining))
    # The UARTs can agree even if the guest renderer never came up.
    health = display_health((root / "console").read_text(errors="ignore"))
    sample = display_sample(root)
    now = link.sampled_at
    print(f"J285 startup timeout  J285 ready={link.j285.ready(now)}  MMI ready={link.mmi.ready(now)}  "
          f"display={health['display']}  ESEL banner={health['renderer']}  "
          f"plane={sample['mode'] if sample else 'missing'}  first frame={first_frame}  "
          f"last frame={sample['frame'] if sample else None}", flush=True)
    if live:
        link_report(link, graphics=True)
    return False


def snapshot(root):
    """Request a new scan of the active primary plane. No cached image or fallback."""
    width, height = 1920, 720
    size = width * height * 4
    request = root / "frame.req"
    with request.open("x+b") as output:
        try:
            deadline = time.monotonic() + 2.5
            while os.fstat(output.fileno()).st_size != size + 8:
                if time.monotonic() > deadline:
                    raise TimeoutError("No current scanout from the J285")
                time.sleep(0.02)
            data = output.read(size)
            frame, different = struct.unpack("<II", output.read(8))
        finally:
            request.unlink(missing_ok=True)
    if len(data) != size or different >= width * height:
        raise ValueError("Invalid J285 frame")
    return frame, different, bitmap(data)


def bitmap(data):
    # A top-down 32-bit Windows bitmap has the same BGRX byte order as i915.
    width, height = 1920, 720
    size = width * height * 4
    if len(data) != size:
        raise ValueError("Invalid J285 BGRX frame size")
    header = struct.pack("<2sIHHIIiiHHIIiiII", b"BM", 54 + size, 0, 0, 54, 40,
                         width, -height, 1, 32, 0, size, 0, 0, 0, 0)
    return header + data


class StartupView(BaseHTTPRequestHandler):
    """Only serve the local wait screen and its read-only state during cold boot."""

    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        port = self.server.server_port
        if self.headers.get("Host") not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
            return self.send_error(403)
        path = self.path.partition("?")[0]
        if path == "/cluster":
            kind = "application/json"
            elapsed = int(time.monotonic() - self.server.started)
            data = json.dumps({"native": True, "instance": self.server.instance,
                               "available": False, "ready": False,
                               "starting": dict(self.server.stage, elapsed=elapsed)}).encode()
        elif path in ("/", "/osm", "/telemetry", "/display"):
            kind = "text/html; charset=utf-8"
            data = (TOOLS / "mmi_j285_wait.html").read_bytes()
        elif path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        else:
            return self.send_error(503)
        self.send_response(200)
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'unsafe-inline'; "
                         "style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'self'")
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command == "GET":
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

    do_HEAD = do_GET


class Dashboard(ThreadingHTTPServer):
    sample = None
    ws_port = 14716

    def progress(self, phase, **fields):
        self.stage = dict(self.stage, phase=phase, **fields)

    def current_panel(self):
        sample = self.sample
        if sample and 0 <= time.monotonic() - sample[0] <= 1:
            return sample[1]
        return {"native": True, "instance": self.instance, "available": False,
                "ready": False, "sync": False, "scanout": "unknown", "stale": True}


@contextmanager
def dashboard(port=3856):
    with Dashboard(("127.0.0.1", port), StartupView) as http:
        http.started = time.monotonic()
        http.instance = os.environ.get("MMI_J285_RUN") or str(time.monotonic_ns())
        http.stage = {"phase": "preparing", "session": 1, "attempt": 0}
        worker = threading.Thread(target=http.serve_forever, name="j285-display", daemon=True)
        worker.start()
        try:
            yield http
        finally:
            http.shutdown()
            worker.join()


async def live_view(root, sender, board_process, companion, media, link, listener, *, telemetry, audio):
    from mmi_esel_arm import Renderer, SAMPLE
    from mmi_radio_menu import RadioView, bridge, server
    from mmi_telemetry import drive, handle

    frame_lock = threading.Lock()
    renderer = Renderer(root)

    class NativeView(RadioView):
        ws_port = listener.ws_port
        view_port = listener.server_port

        def document(self, path):
            if telemetry and path == "/telemetry":
                return (TOOLS / "mmi_telemetry.html").read_bytes(), "text/html; charset=utf-8"
            if telemetry and path == "/display":
                return super().document("/")
            return super().document(path)

        def panel(self, key="status"):
            # There is no PC receiver on this port. Never relay wheel packets.
            return self.server.current_panel() if key == "status" else {"queued": False}

        def do_POST(self):
            if self.path != "/j285/esel.png":
                return super().do_POST()
            if not self.local_control() or self.headers.get("X-MMI-Control") != "esel":
                return self.send_error(403)
            if (self.headers.get("Content-Length") != str(SAMPLE.size)
                    or self.headers.get("Content-Type") != "application/octet-stream"):
                return self.send_error(400)
            if not renderer.ready:
                return self.send_error(503)
            self.connection.settimeout(4)
            self.esel(self.rfile.read(SAMPLE.size))

        def esel(self, body, headers=None):
            try:
                data = renderer.frame(body)
            except ValueError:
                return self.send_error(400)
            except BlockingIOError:
                return self.send_error(429)
            except OSError:
                return self.send_error(503)
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("X-MMI-Renderer", "P3853-ESEL-ARM64")
            for name, value in (headers or {}).items():
                self.send_header(name, str(value))
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self):
            if telemetry and self.path == "/j285/bench.png":
                if (self.headers.get("Host") not in {f"localhost:{self.view_port}", f"127.0.0.1:{self.view_port}"} or
                        self.headers.get("X-MMI-Frame") != "ESEL" or
                        self.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin"):
                    return self.send_error(403)
                # With no PC client yet, DisplayStatus reports no selection.
                # Render the bench's large dials and preserve the actual 0/0
                # in the headers. Never substitute this layer for frame.bmp.
                peer = self.panel()
                trip = peer.get("telemetry", {}).get("values")
                idle = (peer.get("state"), peer.get("context"), peer.get("view")) == (0, 0, 0)
                section = 0 if idle else {176: 0, 32: 1, 48: 2, 16: 3}.get(peer.get("context"))
                view = 1 if idle else peer.get("view")
                if (not peer.get("ready") or not trip or section is None or
                        view not in (1, 2) or not renderer.ready):
                    return self.send_error(503)
                body = SAMPLE.pack(trip["speed"], trip["rpm"], trip["gear"], 14 if trip["gear"] else 13,
                                   view - 1, 0, 300, 1000, section, 0, trip["oil"], 3600, 700,
                                   *([0] * 6))
                return self.esel(body, {"X-MMI-Source": "synthetic", "X-MMI-Speed": trip["speed"],
                                       "X-MMI-Layout": "bench" if idle else "MMI-DisplayStatus",
                                       "X-MMI-RPM": trip["rpm"], "X-MMI-Gear": trip["gear"],
                                       "X-MMI-Context": peer["context"], "X-MMI-View": peer["view"]})
            if self.path != "/j285/frame.bmp":
                return super().do_GET()
            if (self.headers.get("Host") not in {f"localhost:{self.view_port}", f"127.0.0.1:{self.view_port}"} or
                    self.headers.get("X-MMI-Frame") != "J285" or
                    self.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin"):
                return self.send_error(403)
            if not frame_lock.acquire(blocking=False):
                return self.send_error(429)
            try:
                frame, different, data = snapshot(root)
            except (OSError, ValueError):
                return self.send_error(503)
            finally:
                frame_lock.release()
            self.send_response(200)
            self.send_header("Content-Type", "image/bmp")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("X-J285-Frame", str(frame))
            self.send_header("X-J285-Different", str(different))
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

    async def monitor(http):
        j285, mmi = link.j285, link.mmi
        previous = None
        diagnostics = DisplayLog()
        console = root / "console"
        scanout = Scanout()
        while all(p.poll() is None for p in (sender, board_process, companion)):
            ready = link.sample()
            health = diagnostics.sample(console)
            now = time.monotonic()
            gpu = scanout.sample(root)
            state = {
                "native": True, "instance": http.instance, "available": True,
                "media": media, "radio": media, "capture": True,
                "esel": {"ready": renderer.ready, "frames": renderer.frames, "nodes": renderer.nodes,
                         "generation": renderer.generation},
                "startup": health,
                "ready": ready, "sync": j285.sync and mmi.sync, **mmi.display(),
                "beats": min(j285.beats, mmi.beats), "data": mmi.displays + j285.displays,
                "mmi": mmi.summary(), "j285": j285.summary(),
                "scanout": gpu["mode"] if gpu else "unknown", "gpu": gpu,
            }
            if telemetry:
                state["telemetry"] = {"mode": drive.mode, "paused": drive.started is None, "values": drive.sample()}
            if audio:
                state["ssp0"] = audio_sample(root)
            http.sample = (now, state)
            if previous != ready:
                print(f"J285 + P3853          ready={ready}  J285={j285.displays} MMI={mmi.displays}",
                      flush=True)
                previous = ready
            await asyncio.sleep(0.25)
        raise RuntimeError("One of the three guests exited")

    listener.progress("renderer")
    with renderer.managed():
        await server(root, sender, view=NativeView, port=NativeView.view_port, monitor=monitor,
                     listener=listener, transport=handle if telemetry else bridge)


def panel_status(port):
    connection = HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        connection.request("GET", "/cluster")
        reply = connection.getresponse()
        if reply.status != 200:
            raise RuntimeError(f"J285 viewer returned HTTP {reply.status}")
        peer = json.loads(reply.read(8192))
    except ConnectionRefusedError:
        try:
            log = subprocess.check_output(
                ["tmux", "capture-pane", "-pt", "=p3853-j285:"],
                stderr=subprocess.DEVNULL, timeout=2, text=True)
        except (OSError, subprocess.SubprocessError):
            raise RuntimeError("J285 is offline. Start with ./tools/mmi-backend j285 --start --media") from None
        recent = re.findall(r"^(?:Stage 2 (?:load failure|loaded)|gtf2(?:\.APP)? stopped|display init failed) +attempt \d+/\d+$", log, re.M)
        progress = recent[-1] if recent else "preparing the guests"
        raise RuntimeError(f"J285 starting, {progress}. Waiting for the display and both peers.") from None
    finally:
        connection.close()
    if not isinstance(peer, dict) or peer.get("native") is not True:
        raise RuntimeError("J285 live monitor unavailable")
    if peer.get("stale"):
        raise RuntimeError("No current J285 sample. Check the monitor and both guests.")
    if booting := peer.get("starting"):
        raise RuntimeError(f"J285 starting, {booting['phase']}, session {booting['session']}, "
                           f"attempt {booting['attempt']}, {booting['elapsed']}s elapsed")
    return peer


def status():
    peer = panel_status(3856)
    for key, name in (("j285", "J285 SW0088"), ("mmi", "MMI P3853")):
        side = peer[key]
        print(f"{name:20}  heartbeats {side['beats']}  display states {side['displays']}  sync {side['sync']}")
    report_selection("MMI UART status", peer)
    report_selection("J285 UART status", peer["j285"].get("display"))
    gpu = peer.get("gpu")
    video = peer["scanout"]
    if video == "uniform" and gpu and gpu.get("rgb") == 0:
        video = "black"
    print(f"Native video          {video}")
    report_gpu(gpu)
    report_audio(peer.get("ssp0"))
    esel = peer.get("esel", {})
    if esel.get("ready"):
        print(f"P3853 ESEL ARM64      {esel['frames']} frames, nodes {esel['nodes']}")
    else:
        print("P3853 ESEL ARM64      offline, WebGL available")
    report_health(peer.get("startup", {}))
    if not peer["ready"]:
        raise RuntimeError("No current two-way synchronization")
    if "telemetry" in peer:
        trip = peer["telemetry"]
        print(f"Simulated telemetry   {trip['mode']}  {trip['values']}")
        print("http://localhost:3856/telemetry?display=both&central=map")
        print("http://localhost:3856/telemetry?display=both&central=tilt")
    else:
        print("http://localhost:3856/?display=both&map=osm&quadro=j285&central=map")


def check_usb_audio(root, end):
    """Compare full and partial guest reads with the files used for this private stick."""
    tracks = sorted((root / "opt/audio/share/Wavefiles").glob("[0-9][0-9]-*.wav"))
    if len(tracks) != 10:
        raise ValueError("Missing original USB test tracks")
    total = 0
    for i, original in enumerate(tracks, 1):
        name = "TRACK.WAV" if i == 1 else f"TRACK{i:02}.WAV"
        size = original.stat().st_size
        if not 2048 <= size <= 4 * 1024 * 1024:
            raise ValueError(f"Unexpected size of {name}")
        audio = original.read_bytes()
        for start, stop in ((0, size), (1024, 2048), (size - 317, size)):
            partial = start != 0
            status = 206 if partial else 200
            span = f"{start}-{stop - 1}"
            header = f"Range: bytes={span}\r\n" if partial else ""
            expected = audio[start:stop]
            remaining = end - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("USB check deadline reached")
            with socket.socket(socket.AF_UNIX) as upstream:
                upstream.settimeout(min(4, remaining))
                upstream.connect(str(root / "media.sock"))
                upstream.sendall(f"GET /{name} HTTP/1.0\r\n{header}\r\n".encode("ascii"))
                with HTTPResponse(upstream, method="GET") as response:
                    response.begin()
                    if (response.status != status or response.getheader("Content-Length") != str(len(expected))
                            or (partial and response.getheader("Content-Range") != f"bytes {span}/{size}")
                            or response.read(len(expected)) != expected):
                        raise RuntimeError(f"USB data mismatch on {name} (expected HTTP {status})")
        total += size
    print(f"Virtual USB bytes     {total} identical bytes in {len(tracks)} WAV files, {len(tracks)*2} ranges matched")


def media_id(item):
    value = item.get("id") if isinstance(item, dict) else None
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,90}", value):
        raise ValueError("Invalid MMI media ID")
    return value


class MMIPlayer:
    """Use the same P3853 requests from the private test and the running viewer."""

    def __init__(self, connect, note=lambda message: None, before_write=None):
        self.connect = connect
        self.note = note
        self.before_write = before_write
        self.pending = set()

    def waiting(self, source):
        if source not in self.pending:
            self.pending.add(source)
            print(f"MMI initializing      {source}, waiting for the guest", flush=True)

    async def request(self, service, path, command="retrieve", body=None):
        if command != "retrieve" and self.before_write:
            await self.before_write()
        while True:
            async with self.connect() as ws:
                await ws.send(json.dumps(dict(type="actionRequest", requestId=1, command=command,
                                              service=service, path=path, headers=None, body=body or {})))
                reply = json.loads(await asyncio.wait_for(ws.recv(), 4))
            if (not isinstance(reply, dict) or reply.get("requestId") != 1 or
                    reply.get("service") != service or reply.get("type") not in {"actionResponse", "actionError"}):
                raise ValueError(f"Unexpected MMI response for {service}{path}")
            code = reply.get("statusCode")
            # The tuner can report ACTIVE before its RUDI service has registered.
            data = reply.get("body")
            offline = (service == "/radio" and code == 400 and isinstance(data, dict) and
                       data.get("data") == base64.b64encode(b"Specified service /radio has not been tracked").decode())
            if (command == "retrieve" and service in {"/radio", "/media", "/entertainmentcontrol"} and
                    (code in (404, 503) or offline)):
                self.waiting(service)
                await asyncio.sleep(.5)
                continue
            if reply["type"] != "actionResponse" or code != (201 if command == "insert" else 200):
                raise RuntimeError(f"MMI {command} {service}{path} failed ({code})")
            if command != "retrieve":
                return
            rows = data.get("data") if isinstance(data, dict) else None
            if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                raise ValueError(f"Invalid MMI collection {service}{path}")
            return rows

    async def select_source(self, group_type, source_type):
        # A source can still say ACTIVE while another group owns MAIN.
        service = "/entertainmentcontrol"
        requested = activated = False
        while True:
            sources = await self.request(service, "/sources")
            source = next((s for s in sources if s.get("type") == source_type
                           and s.get("relatedTargetType") == "MAIN" and s.get("deviceIndex", 0) == 0), {})
            if source.get("sourceState") not in {"ACTIVE", "READY_FOR_ACTIVATION"}:
                self.waiting(source_type)
                await asyncio.sleep(.5)
                continue
            targets = await self.request(service, "/targets")
            groups = await self.request(service, "/groups")
            target, = (t for t in targets if t.get("type") == "MAIN")
            group, = (g for g in groups if g.get("relatedTargetType") == "MAIN" and g.get("type") == group_type)
            if (target.get("activeGroup") or {}).get("id") != media_id(group):
                if not requested:
                    uri = group.get("uri")
                    if uri != "rudi:/entertainmentcontrol$/groups/" + media_id(group):
                        raise ValueError("Unexpected MMI group reference")
                    await self.request(service, "/targets/" + media_id(target), "update", {"activeGroup": uri})
                    requested = True
            elif (source["sourceState"] == "ACTIVE" and
                  (group.get("activeSource") or {}).get("id") == media_id(source) and
                  (source_type != "USB" or source.get("player"))):
                self.note(f"MMI MAIN confirmed  {group_type} {source_type}")
                print(f"MMI MAIN              {group_type} {source_type} ACTIVE")
                return source
            elif source["sourceState"] == "READY_FOR_ACTIVATION" and not activated:
                await self.request(service, "/sources/" + media_id(source), "update",
                                   {"activationState": "ACTIVATION_RUNNING"})
                activated = True
            await asyncio.sleep(.3)

    async def fm_entry(self, path):
        # During registration P3853 can return HTTP 200 with an empty list.
        while True:
            rows = [r for r in await self.request("/radio", path)
                    if r.get("list") == "FM" and (path == "/tuners" or r.get("isSelected"))]
            if len(rows) == 1:
                return rows[0]
            if rows:
                raise ValueError(f"Ambiguous FM selection in /radio{path}")
            self.waiting("/radio" + path)
            await asyncio.sleep(.3)

    async def tune_radio(self, numbers):
        from mmi_radio_menu import STATIONS

        tuner = await self.fm_entry("/tuners")
        for number in numbers:
            name = f"Rai Radio {number}"
            async with asyncio.timeout(8):
                while True:
                    rows = [s for s in await self.request("/radio", "/stations") if s.get("list") == "FM"]
                    matches = [i for i, s in enumerate(rows) if s.get("name") == name
                               and s.get("frequencyKhz") == STATIONS[name]]
                    if len(matches) == 1:
                        break
                    await asyncio.sleep(.3)
                await self.request("/radio", "/tuners/" + media_id(tuner), "update", {"selectedStationIndex": matches[0]})
                while True:
                    selected = [(s.get("name"), s.get("frequencyKhz")) for s in await self.request("/radio", "/stations")
                                if s.get("list") == "FM" and s.get("isSelected")]
                    if selected == [(name, STATIONS[name])]:
                        break
                    await asyncio.sleep(.3)
            print(f"Virtual FM selected   {name}  {STATIONS[name]} kHz")
            self.note(f"MMI FM confirmed  {name}")

    async def current_source(self):
        service = "/entertainmentcontrol"
        target, = (r for r in await self.request(service, "/targets") if r.get("type") == "MAIN")
        group_id = media_id(target.get("activeGroup"))
        group, = (g for g in await self.request(service, "/groups")
                  if g.get("id") == group_id and g.get("relatedTargetType") == "MAIN")
        source_id = media_id(group.get("activeSource"))
        sources = await self.request(service, "/sources")
        source, = (s for s in sources if s.get("id") == source_id and s.get("relatedTargetType") == "MAIN")
        if source.get("sourceState") != "ACTIVE":
            raise RuntimeError("The MMI has no active MAIN source")
        return source

    async def track(self, player_id):
        rows = await self.request("/media", "/players")
        row, = (r for r in rows if r.get("id") == player_id)
        index, seconds, duration = (row.get(k) for k in ("playviewListEntryIndex", "currentPlaytime", "totalPlayTime"))
        if (row.get("numberOfPlayviewListEntries") != 10 or type(index) is not int or not 0 <= index < 10 or
                row.get("fileName") != ("TRACK.WAV" if index == 0 else f"TRACK{index + 1:02}.WAV") or
                type(duration) is not int or type(seconds) is not int or not 0 <= seconds <= duration or
                row.get("playbackState") not in {"PLAYING", "PAUSED", "STOPPED", "READY_TO_PLAY"}):
            raise RuntimeError("The P3853 USB catalog or playback position is unavailable")
        return row

    async def control(self, action, number):
        if action == "fm":
            await self.select_source("TUNER", "FM")
            await self.tune_radio((number,))
            if (await self.current_source()).get("type") != "FM":
                raise RuntimeError("The MMI changed source while tuning FM")
            return
        if action == "usb":
            source = await self.select_source("MEDIA", "USB")
        else:
            source = await self.current_source()
        if action == "status" and source.get("type") == "FM":
            from mmi_radio_menu import STATIONS

            station = await self.fm_entry("/stations")
            khz = station.get("frequencyKhz")
            if type(khz) is not int or not 0 < khz <= 108000:
                raise ValueError("Invalid MMI FM frequency")
            if media_id(await self.current_source()) != media_id(source):
                raise RuntimeError("The MMI changed source while reading FM")
            label = next((name for name, value in STATIONS.items() if value == khz and station.get("name") == name), "")
            print(f"Virtual FM selected   {label}  {khz} kHz")
            return
        if source.get("type") != "USB" or source.get("deviceIndex", 0) != 0:
            raise RuntimeError("USB 1 is not active. Select a track with --player usb 1..10 first.")
        player_id = media_id(source.get("player"))
        row = await self.track(player_id)
        if action != "status":
            original = index = row["playviewListEntryIndex"]
            elapsed = row["currentPlaytime"]
            state = "PLAYING"
            offset = None
            if action in ("usb", "next", "prev"):
                index = number - 1 if action == "usb" else (index + (1 if action == "next" else -1)) % 10
                body = {"playviewListEntryIndex": index}
                offset = 0
            elif action == "seek":
                if number >= row["totalPlayTime"]:
                    raise ValueError(f"Seek must be below {row['totalPlayTime']} seconds for this track")
                body = {"currentPlaytime": number}
                offset = number
            elif action in ("play", "pause"):
                state = "PLAYING" if action == "play" else "PAUSED"
                body = {"playbackState": state}
            else:
                raise ValueError("Invalid MMI player command")
            path = "/players/" + player_id
            await self.request("/media", path, "update", body)
            previous = offset == 0 and index == (original - 1) % 10 and elapsed > 1
            async with asyncio.timeout(5):
                while True:
                    await asyncio.sleep(.2)
                    row = await self.track(player_id)
                    if (row["playbackState"] == state and row["playviewListEntryIndex"] == index and
                            (offset is None or offset <= row["currentPlaytime"] <= offset + 1)):
                        break
                    # P3853 can interpret the previous index as rewind-to-start.
                    # Ask for that absolute index once more only after observing the rewind.
                    if (previous and row["playviewListEntryIndex"] == original and row["currentPlaytime"] == 0 and
                            row["playbackState"] == "PLAYING"):
                        if media_id(await self.current_source()) != media_id(source):
                            raise RuntimeError("The MMI changed source during USB rewind")
                        previous = False
                        print("Virtual USB rewind    confirmed, selecting the previous track")
                        await self.request("/media", path, "update", body)
            if media_id(await self.current_source()) != media_id(source):
                raise RuntimeError("The MMI changed source during USB playback")
        print(f"Virtual USB           {row['fileName']}  {row['playbackState']}  "
              f"{row['currentPlaytime']}/{row['totalPlayTime']} s")


def parse_player(words):
    if len(words) == 1 and words[0] in ("status", "play", "pause", "next", "prev"):
        return words[0], None
    if len(words) == 2 and re.fullmatch(r"[0-9]{1,4}", words[1]):
        action, number = words[0], int(words[1])
        if action == "seek" or (action == "fm" and 1 <= number <= 3) or (action == "usb" and 1 <= number <= 10):
            return action, number
    raise ValueError("Use --player status, usb 1..10, fm 1..3, play, pause, next, prev or seek SEC")


async def player_command(action, number, *, viewer, port):
    from websockets.asyncio.client import connect
    from websockets.exceptions import WebSocketException

    async def active_panel():
        panel = await asyncio.to_thread(panel_status, viewer)
        if panel.get("available") is not True or panel.get("ready") is not True:
            raise RuntimeError("The paired MMI is not ready")
        if panel.get("media") is not True:
            raise RuntimeError("This MMI was started without --media")
        return panel

    peer = await active_panel()

    async def same_panel():
        # A cold start can outlast an entire viewer instance.
        if (await active_panel()).get("instance") != peer.get("instance"):
            raise RuntimeError("The MMI session changed while waiting for the player")

    def channel():
        path = "/probe" if action == "status" and "telemetry" in peer else "/"
        return connect(f"ws://127.0.0.1:{port}{path}", origin=f"http://localhost:{viewer}", proxy=None,
                       compression=None, open_timeout=3, close_timeout=1, max_size=8388608)

    try:
        async with asyncio.timeout(50):
            await MMIPlayer(channel, before_write=same_panel).control(action, number)
    except TimeoutError:
        raise RuntimeError(f"No MMI confirmation for {action} before the timeout. Check --player status.") from None
    except WebSocketException:
        raise RuntimeError("The local MMI control connection is unavailable") from None


async def exercise_controls(root, link, end):
    """Act as a PC display on the disposable MMI only. Observe both UARTs independently."""
    from mmi_telemetry import guest as rudi

    player = MMIPlayer(lambda: rudi(root / "r.sock", "http://localhost:3856"), link.note)
    request = player.request

    async def display(context, view, focus=2):
        # RUDI encodes MMI focus as 2. On the MMI status channel it is 8.
        core = dict(viewsize=view, focus=focus, leftFlapState=0, rightFlapState=0)
        body = dict(context=context, sessionId=0, state=3, style=0, coreData=core)
        expected = dict(state=3, context=context, view=view, focus={1: 1, 2: 8}[focus])
        path = "/mmidisplaystatuses"
        if not link.sample() or link.mmi.display() == expected:
            raise RuntimeError("The MMI test requires a synchronized, distinct starting selection")
        peers = (link.mmi, link.j285)
        generation = tuple(p.generation for p in peers)
        before = link.mmi.changes
        link.note(f"MMI request  context {context} view {view} RUDI focus {focus}")
        await request("/kombisync", path, "insert", body)
        rows = await request("/kombisync", path)
        if not any(all(row.get(k) == v for k, v in body.items()) for row in rows):
            raise RuntimeError("The MMI did not confirm its display status over RUDI")
        link.note(f"MMI RUDI confirmed  context {context} view {view} focus {focus}")
        deadline = time.monotonic() + 5
        while link.mmi.changes <= before or link.mmi.display() != expected:
            if time.monotonic() >= deadline:
                raise RuntimeError(f"No matching MMI UART status for context {context}, view {view}")
            await asyncio.sleep(.1)
        # Wait for a new independent J285 message, not necessarily an echo.
        selected = link.mmi.changes
        before = link.j285.displays
        while link.j285.displays <= before:
            if time.monotonic() >= deadline:
                raise RuntimeError("Missing new J285 display status")
            await asyncio.sleep(.1)
        if not link.sample() or generation != tuple(p.generation for p in peers):
            raise RuntimeError("Lost KombiSync during the control test")
        if link.mmi.changes != selected or link.mmi.display() != expected:
            raise RuntimeError("MMI selection changed while awaiting the independent J285 message")
        report_selection("MMI RUDI + UART", link.mmi.display())
        report_selection("J285 UART status", link.j285.display())

    async def position(state, index=6):
        row = await player.track(player_id)
        name, seconds = row.get("fileName"), row.get("currentPlaytime")
        if row["playbackState"] != state or row["playviewListEntryIndex"] != index:
            raise RuntimeError(f"Virtual USB did not confirm {state} on track {index + 1}")
        return name, seconds

    for context, view in ((176, 1), (32, 1), (176, 1), (48, 1), (16, 1), (32, 2), (32, 1)):
        await display(context, view)
    await display(32, 1, 1)
    await display(32, 1, 2)

    usb = await player.select_source("MEDIA", "USB")
    player_id = media_id(usb["player"])
    # Track 7 is long enough to verify the pause without a natural track change.
    for index in (6, 5, 6):
        await request("/media", "/players/" + player_id, "update", {"playviewListEntryIndex": index})
        await asyncio.sleep(.8)
        name, seconds = await position("PLAYING", index)
        if seconds > 1:
            raise RuntimeError("The new USB track did not start at the beginning")
        print(f"Virtual USB selected  {name}  {seconds} s")
    await request("/media", "/players/" + player_id, "update", {"currentPlaytime": 4})
    await asyncio.sleep(.8)
    name, previous = await position("PLAYING")
    if not 4 <= previous <= 5:
        raise RuntimeError("USB seek was not observed on track 7")
    print(f"Virtual USB seek      {name}  {previous} s")
    for state in ("PLAYING", "PAUSED", "PLAYING"):
        await request("/media", "/players/" + player_id, "update", {"playbackState": state})
        await asyncio.sleep(1.2)
        first = await position(state)
        await asyncio.sleep(2.4)
        last = await position(state)
        print(f"Virtual USB {state:9} {first[0]} {first[1]} s -> {last[0]} {last[1]} s")
        if (not previous <= first[1] <= previous + 3 or
                (state == "PAUSED" and last != first) or (state == "PLAYING" and last[1] <= first[1])):
            raise RuntimeError(f"Unexpected USB playhead movement during {state}")
        previous = last[1]
        link.note(f"USB playhead confirmed  {state}")
    await player.select_source("TUNER", "FM")
    await player.tune_radio((2, 3, 1))
    usb = await player.select_source("MEDIA", "USB")
    player_id = media_id(usb["player"])
    await request("/media", "/players/" + player_id, "update", {"playviewListEntryIndex": 6})
    await asyncio.sleep(.8)
    first = await position("PLAYING")
    await asyncio.sleep(1.6)
    last = await position("PLAYING")
    if last[1] <= first[1]:
        raise RuntimeError("USB playback did not resume after FM")
    print(f"Virtual USB after FM  {last[0]}  {first[1]} s -> {last[1]} s")
    await display(176, 2)
    await display(176, 1)
    await asyncio.to_thread(check_usb_audio, root, end)
    print("MMI controls          11 RUDI and UART selections, USB track, seek, pause, resume, FM and USB return confirmed")
    print("J285 controls         independent UART activity only, menu response unverified")


async def observe_timed(root, guests, link, scanout, end, controls):
    """Keep collecting UART, scanout and timeout observations while RUDI is busy."""
    check = asyncio.create_task(exercise_controls(root, link, end)) if controls else None
    while True:
        if any(p.poll() is not None for p in guests):
            raise RuntimeError("A guest stopped before the end of the observation")
        if link:
            link.sample()
        if scanout:
            scanout.sample(root)
        remaining = end - time.monotonic()
        if remaining <= 0:
            break
        await asyncio.sleep(min(0.25, remaining))
    if check:
        if not check.done():
            check.cancel()
            return "MMI control test timed out"
        if error := check.exception():
            return f"MMI control test failed: {error}"
    return None


def session(args, retry, listener=None):
    with tempfile.TemporaryDirectory(prefix="mmi-j285-", dir="/tmp") as work:
        root = Path(work)
        command = board(root, args.paired, observe=not args.live, hmi_test=args.hmi_test)
        wire_companion(root, command, graphics=args.graphics, audio=args.hda, dac=args.dac, live=args.live,
                       spi_test=args.spi_test, video_test=args.video_test)
        peer = partner(root, live=args.live or args.controls_test, media=args.media) if args.paired else nullcontext()
        with peer as sender:
            with boot(root, command, args.graphics, listener,
                      interactive=args.live or args.controls_test) as (process, companion):
                started = time.monotonic()
                link = Link(root, live=args.live, trace=args.hmi_test) if args.paired else None
                scanout = Scanout(hmi_test=args.hmi_test) if args.graphics and not args.live else None
                initialized = True
                if link and args.graphics:
                    if listener:
                        listener.progress("serial")
                    guests = sender, process, companion
                    cutoff = started + min(26, args.duration or 26)
                    initialized = wait_for_pair(root, link, guests, cutoff, live=args.live, scanout=scanout)
                    if not initialized:
                        if retry:
                            return False
                        if args.live:
                            raise RuntimeError("Could not start the native display pair")
                if args.live:
                    asyncio.run(live_view(root, sender, process, companion, args.media, link, listener,
                                          telemetry=args.telemetry, audio=args.hda or args.dac))
                    return True
                guests = (process, companion, sender) if sender else (process, companion)
                error = asyncio.run(observe_timed(root, guests, link, scanout, started + args.duration,
                                                  args.controls_test and initialized))
                stalled = scanout is not None and not scanout.fresh()
        report(root, link, graphics=args.graphics, spi_test=args.spi_test, video_test=args.video_test,
               hmi_test=args.hmi_test, timeout_seen=scanout.timeout_seen if scanout else None)
        if stalled:
            raise RuntimeError("No current scanout progression at the end of the observation")
        if not initialized:
            raise RuntimeError("Could not confirm both display startup and two-way synchronization")
        if error:
            raise RuntimeError(error)
    return True



def interrupted(signum, frame):
    raise KeyboardInterrupt


def _arm_observation(arm, work, handoff):
    cmd = [
        arm, "-machine", "kss-lab", "-no-user-config", "-nodefaults",
        "-nic", "none", "-display", "none", "-monitor", "none", "-serial", "none",
        "-accel", "tcg", "-icount", "shift=3,sleep=off", "-kernel", "app.bin",
    ]
    if handoff:
        cmd.extend(["-append", "handoff"])
    result = subprocess.run(cmd, cwd=work, text=True, capture_output=True, timeout=90)
    lines = [line for line in result.stderr.splitlines() if line.startswith("KSS stop=")]
    if result.returncode or len(lines) != 1:
        raise RuntimeError(f"No ARM observation. {result.stderr[-400:].strip()}")
    values = dict(pair.split("=", 1) for pair in lines[0].split()[1:])
    required = {
        "stop", "handoff", "clock_ns", "pc", "entry", "dma", "dma_faults", "errors",
        "nmi", "eoi", "vectors", "svc", "aborts", "prefetch", "ifar", "undefined", "denied",
        "unmapped", "unmapped_write", "hwdt", "swdt",
        "corrected", "wflash", "atcm", "btcm", "sram", "backup", "mfs_reads",
        "lcde_writes", "mfs_writes", "mfs_status", "mfs_tx", "gears", "profiles",
        "matches", "last", "write",
    }
    if (required - values.keys() or values["handoff"] != str(int(handoff))
            or values["unmapped_write"] not in {"0", "1"}):
        raise RuntimeError("Unexpected kss-lab report. Repeat with --build")
    return values


def probe_kss(block="50"):
    """Compare two hardware initializations, not a full cluster boot."""
    arm = EMU / "qemu-system-arm"
    if not arm.is_file():
        raise RuntimeError("Private ARM emulator missing. Repeat with --build")
    machines = subprocess.check_output([arm, "-machine", "help"], timeout=8, text=True)
    if not re.search(r"^kss-lab\s", machines, re.MULTILINE):
        raise RuntimeError("The installed emulator predates kss-lab. Repeat with --build")
    print("J285 SW0088           original ARM blocks, experimental Cortex-R5F bench")
    print("Isolation             no boot ROM, no connected peer, no panel output")
    print("Time                  virtual, instruction-count based")
    print("Baseline              Fast-CR, empty MPU. Both runs use modeled R5 behavior.")
    for number in ("50", "21", "22") if block == "all" else (block,):
        with tempfile.TemporaryDirectory(prefix="mmi-kss-", dir="/tmp") as work:
            (Path(work) / "app.bin").write_bytes(kss_firmware(number))
            mode = "PLL0 up" + (", 16 MPU entries from block 50" if number == "50" else "")
            print(f"Block {number}              experimental handoff with {mode}", flush=True)
            for handoff in (False, True):
                info = _arm_observation(arm, work, handoff)
                label = "Handoff" if handoff else "Baseline"
                ms = int(info["clock_ns"]) / 1e6
                print(f"{label:<22}{info['stop']} at {ms:.6f} ms  PC 0x{info['pc']}", flush=True)
                if info["stop"] == "instruction-abort-limit":
                    print(f"First fetch fault     0x{info['ifar']}")
                if int(info["unmapped"], 16):
                    op = "write" if info["unmapped_write"] == "1" else "read"
                    print(f"First unmapped fault  {op} at 0x{info['unmapped']}")
                if int(info["errors"]) or not int(info["dma"]):
                    raise RuntimeError("Incomplete DMA observation")
        print(f"Handoff entry         0x{info['entry']}  RUN updates {info['profiles']}  "
              f"clock ramps {info['gears']}  timer matches {info['matches']}")
        print(f"DMA                   {info['dma']} completed  {info['dma_faults']} rejected")
        if int(info["dma_faults"]) or int(info["nmi"]):
            print(f"DMA interrupt         NMI 13 dispatched {info['nmi']}  acknowledged {info['eoi']}")
        print(f"Exceptions            SVC {info['svc']}  data {info['aborts']}  "
              f"fetch {info['prefetch']}  undefined {info['undefined']}")
        if number == "50":
            print(f"ECC corrections       TCFLASH AXI {info['corrected']}  work flash {info['wflash']}")
            print(f"ECC test events       ATCM {info['atcm']}  BTCM {info['btcm']}  "
                  f"SRAM {info['sram']}  backup {info['backup']}")
        print(f"Register activity     LCDE writes {info['lcde_writes']}  "
              f"MFS writes {info['mfs_writes']}  MFS reads {info['mfs_reads']}")
        print(f"Serial activity       status reads {info['mfs_status']}  TX data writes {info['mfs_tx']}")
        print(f"Last mapped I/O       0x{info['last']}  last register write 0x{info['write']}")
    print("Result                observations only, cluster startup not established")


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--player", metavar="COMMAND", nargs="+",
                        help="Virtual MMI on port 3856: status, usb 1..10, fm 1..3, play, pause, next, prev, seek SEC")
    parser.add_argument("--status", action="store_true", help="Check the active pair on port 3856")
    parser.add_argument("--build", action="store_true", help="Build a private QEMU 11.1.3 before boot")
    parser.add_argument("--kss", nargs="?", const="50", choices=("50", "21", "22", "all"),
                        help="Compare ARM startup profiles in isolation (default block 50)")
    parser.add_argument("--paired", action="store_true", help="Attach an isolated P3853 guest to J285 UART0")
    parser.add_argument("--graphics", action="store_true", help="Enable experimental i915, VT-d and scanout")
    parser.add_argument("--hda", action="store_true", help="Attach the experimental silent audio controller")
    parser.add_argument("--dac", action="store_true",
                        help="Include silent HDA and the experimental I2C2 audio registers at 0x18 on GSI 20")
    parser.add_argument("--spi-test", action="store_true",
                        help="Measure SPI1 host TX with synthetic GPIO edges, no KSS (timed graphics run)")
    parser.add_argument("--video-test", action="store_true",
                        help="Measure the native primary plane on every observed refresh (timed run)")
    parser.add_argument("--hmi-test", action="store_true",
                        help="Measure SW0088 code activity and primary video in a timed run")
    parser.add_argument("--controls-test", action="store_true",
                        help="Exercise MMI menus, focus, virtual USB and FM in a private paired HMI test (default 90s)")
    parser.add_argument("--live", action="store_true", help="Run the native pair and serve the PC display on port 3856")
    parser.add_argument("--media", action="store_true", help="Add the virtual tuner and read-only USB to the live MMI")
    parser.add_argument("--telemetry", action="store_true", help="Add simulated drive signals to the paired MMI")
    parser.add_argument("--duration", type=int,
                        help="Timed observation in seconds, 12 to 180 (default 46, or 90 with --controls-test)")
    args = parser.parse_args()
    if args.player:
        if len(sys.argv) != 2 + len(args.player) or sys.argv[1] != "--player":
            parser.error("--player must be used on its own")
        try:
            action, number = parse_player(args.player)
        except ValueError as exc:
            parser.error(str(exc))
        asyncio.run(player_command(action, number, viewer=3856, port=14716))
        return
    if args.kss:
        if any(value is not None and value is not False for key, value in vars(args).items()
               if key not in {"build", "kss"}):
            parser.error("--kss is an isolated observation, optionally with --build")
        if args.build:
            subprocess.run([TOOLS / "mmi-j285-build"], check=True)
        probe_kss(args.kss)
        return
    if args.status:
        if len(sys.argv) != 2:
            parser.error("--status must be used on its own")
        status()
        return
    if args.controls_test:
        if args.live:
            parser.error("--controls-test is only available on a disposable timed pair")
        args.paired = args.hmi_test = args.media = True
        if args.duration is None:
            args.duration = 90
    if args.hmi_test:
        args.video_test = True
    if args.spi_test or args.video_test:
        if args.live:
            parser.error("--spi-test, --video-test and --hmi-test are only available for timed runs")
        args.graphics = True
    if args.live:
        if args.duration is not None:
            parser.error("--duration is only available for timed runs")
        args.paired = args.graphics = True
    elif (args.media and not args.controls_test) or args.telemetry:
        parser.error("--media requires --live or --controls-test, --telemetry requires --live")
    elif args.duration is None:
        args.duration = 46
    elif not 12 <= args.duration <= 180:
        parser.error("--duration must be between 12 and 180")
    if args.build:
        subprocess.run([TOOLS / "mmi-j285-build"], check=True)
    if not all((EMU / f"qemu-system-{arch}").is_file() for arch in ("x86_64", "arm")):
        parser.error("Private x86 and ARM emulators are required. Repeat with --build")
    if args.dac:
        require_dac(QEMU)
    if args.video_test:
        props = subprocess.check_output([QEMU, "-device", "apollo-500,help"], timeout=8, text=True)
        if "x-scan-each=" not in props:
            parser.error("This private QEMU has no video probe. Repeat with --build")
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, interrupted)
    os.umask(0o077)
    duration = "live" if args.live else f"{args.duration}s"
    print(f"J285 SW0088  4 cores  2 GiB  eMMC snapshot  SAMV71B  {duration}", flush=True)
    if args.dac:
        print("Audio model           silent HDA, I2C2 address 0x18, GSI 20 sampled every 1 ms", flush=True)
    attempts = 5 if args.paired and args.graphics and (args.live or args.duration >= 26) else 1
    with dashboard() if args.live else nullcontext() as listener:
        for attempt in range(1, attempts + 1):
            if listener:
                listener.progress("preparing", session=attempt, sessions=attempts, attempt=0)
            try:
                if session(args, retry=attempt < attempts, listener=listener):
                    return
            except StageUnavailable:
                if attempt == attempts:
                    raise
            print(f"Restarting guests     fresh snapshots {attempt + 1}/{attempts}", flush=True)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
