"""Verify local 8Y0 920 790 assets or explicitly probe stage 1 in offline QEMU."""

import argparse
import ctypes
import ctypes.util
import hashlib
import json
import re
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import zlib
from functools import lru_cache
from pathlib import Path
from threading import Timer


_TOOLS = Path(__file__).resolve().parent
_DECODED = _TOOLS.parent / ".local-mmi/j285/decoded"
_MIB = 1024 * 1024
_IMAGE_LIMITS = {"60": 24 * _MIB, "64": 8 * _MIB, "66": 64 * _MIB}
_ARM_BLOCKS = {
    "21": (162_464, "c45f57efdf2e6952aa907cddf2b6d741db081fd807b6633c2a6d32feab646232"),
    "22": (162_464, "42c300ca1bf5b8813e7af1f560251b717be1da3195eb20145ddf8c242258f408"),
    "50": (3_044_080, "3d822bbaee1aee42a57483e0ac6e71f0f69b21d741301c222113f10408121794"),
}
_LZ4_LIMIT = 96 * _MIB
ASSETS_SHA256 = "a3927ec1f8dba90a11fb833ea761912983e4590f6fa48d81fb13fee8f3926905"
PREVIEW_SCENES = (
    "AU651_Tubes", "AU651_Tubes_RS", "AU651_SportTubes_RS", "AU651_Sport_Tubes",
    "AU491_Tubes_Dynamik", "DigitalDisplays", "BoardComputer", "TabBar", "StatusBar",
    "AU_BasicElements", "Logo", "A3_Sportback_CarOutline", "A3_Limo_CarOutline",
    "A3_Sportback_EnergyFlow", "FASLernscreen", "NavStatusBar", "VZE", "oilBar", "Misc",
)
_SCENES = PREVIEW_SCENES + ("CommonShaders", "fonts_latin")


def _check_fat(data: bytes) -> None:
    if len(data) < 512 or data[510:512] != b"\x55\xaa" or data[54:62] != b"FAT12   ":
        raise ValueError("Expected a FAT12 volume")
    sector_size = struct.unpack_from("<H", data, 11)[0]
    sectors = struct.unpack_from("<H", data, 19)[0] or struct.unpack_from("<I", data, 32)[0]
    if sector_size != 512 or sectors * sector_size != len(data):
        raise ValueError("Invalid FAT12 volume size")


def _read_block(block: str, limit: int) -> bytes:
    paths = list(_DECODED.glob(f"BF_8Y0920790_{block}_*.bin"))
    if len(paths) != 1 or paths[0].is_symlink() or not paths[0].is_file():
        raise ValueError(f"Expected one regular file for block {block}")
    with paths[0].open("rb") as source:
        compressed = source.read(limit + 1)
    if len(compressed) > limit:
        raise ValueError("Compressed image exceeds size limit")
    return compressed


def _unpack_lzss(data: bytes, expected: int) -> bytes:
    """Decode the SW0088 A0 stream. Back-references may overlap their output."""
    out = bytearray()
    pos = 0
    while pos < len(data) and len(out) < expected:
        flags = data[pos]
        pos += 1
        for bit in (128, 64, 32, 16, 8, 4, 2, 1):
            if len(out) == expected:
                break
            if pos >= len(data):
                raise ValueError("Truncated LZSS token")
            if flags & bit:
                if pos + 2 > len(data):
                    raise ValueError("Truncated LZSS reference")
                length, distance = divmod(struct.unpack_from(">H", data, pos)[0], 1024)
                pos += 2
                if not 0 < distance <= len(out) or not 0 < length <= expected - len(out):
                    raise ValueError("Invalid LZSS reference")
                for _ in range(length):
                    out.append(out[-distance])
            else:
                out.append(data[pos])
                pos += 1
    if len(out) != expected or pos != len(data):
        raise ValueError("LZSS size mismatch or trailing data")
    return bytes(out)


def kss_firmware(block: str = "50") -> bytes:
    """Limit the bench to the three ARM blocks from the local SW0088 package."""
    if block not in _ARM_BLOCKS:
        raise ValueError("Unsupported SW0088 ARM block")
    size, digest = _ARM_BLOCKS[block]
    data = _unpack_lzss(_read_block(block, min(size, 2 * _MIB)), size)
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError(f"Unexpected SW0088 ARM block {block}")
    return data


def image(block: str) -> bytes:
    """Read exactly one of the three locally decoded zlib streams."""
    if block not in _IMAGE_LIMITS:
        raise ValueError("Unsupported display block")
    limit = _IMAGE_LIMITS[block]
    compressed = _read_block(block, limit)
    stream = zlib.decompressobj()
    data = stream.decompress(compressed, limit + 1)
    if len(data) > limit or not stream.eof or stream.unused_data:
        raise ValueError("Oversized, incomplete or concatenated zlib stream")
    if block == "66":
        _check_fat(data)
    else:
        role, stage = (b"ABL\0", b"STAGE1\0") if block == "60" else (b"IFS\0", b"STAGE2\0")
        if (len(data) < 4096 or data[:8] != b"ESO_BIN\0" or data[32:36] != role
                or data[48:55] != stage or struct.unpack_from("<I", data, 76)[0] != 4096):
            raise ValueError(f"Unexpected ESO_BIN layout for block {block}")
    return data


@lru_cache(maxsize=1)
def _decoder():
    path = ctypes.util.find_library("lz4")
    if not path and sys.platform == "darwin":
        path = next((str(p) for base in ("/opt/homebrew", "/usr/local")
                     if (p := Path(base) / "opt/lz4/lib/liblz4.dylib").is_file()), None)
    if not path:
        raise RuntimeError("Local liblz4 is required")
    decode = ctypes.CDLL(path).LZ4_decompress_safe
    decode.argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
    decode.restype = ctypes.c_int
    return decode


def decompress_lz4(data: bytes, size: int) -> bytes:
    """Decode a raw LZ4 block with a bounded, exact output size."""
    if not 0 < size <= _LZ4_LIMIT or not 0 < len(data) <= _LZ4_LIMIT:
        raise ValueError("Invalid LZ4 block size")
    target = ctypes.create_string_buffer(size)
    if _decoder()(data, target, len(data), size) != size:
        raise ValueError("LZ4 output size mismatch")
    return target.raw


def _archive(data: bytes, limit: int) -> bytes:
    if len(data) < 16 or data[4:8] != b"\x004ZL":
        raise ValueError("Missing LZ4 block header")
    packed, size = struct.unpack_from("<II", data, 8)
    if packed > len(data) - 16 or size > limit:
        raise ValueError("LZ4 block exceeds container")
    return decompress_lz4(data[16:16 + packed], size)


def stage2() -> bytes:
    """Reconstruct the in-memory FAT12 volume from the stage 2 IFS."""
    data = image("64")
    packed, size, stride, start = struct.unpack_from("<4I", data, 64)
    if packed != len(data) - start or stride != 0x40000 or not 0 < size <= _LZ4_LIMIT:
        raise ValueError("Invalid stage 2 layout")
    volume = bytearray()
    for offset in range(start, len(data), stride):
        volume.extend(_archive(data[offset:offset + stride], size - len(volume)))
    if len(volume) != size:
        raise ValueError("Incomplete stage 2 volume")
    result = bytes(volume)
    _check_fat(result)
    return result


def stage1() -> tuple[bytes, bytes, str]:
    """Return the stage 1 IPK executable, initrd and console as inert data."""
    data = image("60")
    start = 4096
    if len(data) < start + 44 or data[start:start + 4] != b"ipk.":
        raise ValueError("Missing stage 1 IPK header")
    size, header = struct.unpack_from("<II", data, start + 12)
    cmd, exe, gap, ram = struct.unpack_from("<4I", data, start + 28)
    if (header != 44 or cmd > 256 or size != cmd + exe + gap + ram
            or start + header + size > len(data)):
        raise ValueError("Invalid stage 1 IPK layout")
    pos = start + header
    console = data[pos:pos + cmd].strip().decode("ascii")
    pos += cmd
    elf = data[pos:pos + exe]
    pos += exe + gap
    initrd = data[pos:pos + ram]
    if not elf.startswith(b"\x7fELF\x01\x01\x01") or not initrd.startswith(b"eMMCboot"):
        raise ValueError("Unexpected stage 1 payloads")
    return elf, initrd, console


def ethernet_firmware(initrd: bytes) -> bytes:
    """Extract the original SAMV71B program embedded in the SW0088 Ethernet service."""
    header = 16 + 24 * 20
    if len(initrd) < header + 24:
        raise ValueError("Missing Ethernet service in stage 1")
    start, address, packed, raw, size, tag = struct.unpack_from("<6I", initrd, header)
    if ((address, raw, size, tag) != (0x28208000, 0x20DC90, 0x20DC90, 0x34)
            or start < header + 24 or start + packed > len(initrd)):
        raise ValueError("Expected the SW0088 Ethernet service")
    segment = decompress_lz4(initrd[start:start + packed], raw)
    program = segment[0x1E5740:0x1E5740 + 0xDC50]
    if hashlib.sha256(program).hexdigest() != "f2bfc46ca99a5d1edb7753935e6451d078f25c24e7cee2d8c32c2e6d955fa65e":
        raise ValueError("Unexpected SAMV71B image")
    return program


def _counts(data: bytes) -> tuple[int, int]:
    """Read the ESEL texture (0x8) and mesh (0x200) chunk counts."""
    if len(data) < 24 or data[:4] != b"ESEL":
        raise ValueError("Missing ESEL header")
    chunks, pos, size = struct.unpack_from("<III", data, 12)
    if pos != 24 or size != len(data) or chunks > (size - pos) // 24:
        raise ValueError("Invalid ESEL size")
    counts = {8: 0, 0x200: 0}
    for _ in range(chunks):
        if pos + 24 > size:
            raise ValueError("Incomplete ESEL chunk")
        kind, length, payload = struct.unpack_from("<III", data, pos)
        if length != 24 + payload or pos + length > size:
            raise ValueError("Invalid ESEL chunk length")
        if kind in counts:
            if payload < 4:
                raise ValueError("Missing ESEL resource count")
            counts[kind] += struct.unpack_from("<I", data, pos + 24)[0]
        pos += length
    if pos != size:
        raise ValueError("Trailing ESEL data")
    return counts[8], counts[0x200]


def _read_scene(volume: Path, name: str) -> bytes:
    result = subprocess.run(
        ["mtype", "-i", volume, f"::/scenes/{name}.iaa"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        check=True, timeout=15,
    )
    return _archive(result.stdout, _LZ4_LIMIT)


def scene(name: str) -> bytes:
    """Read one allowlisted ESEL scene from a temporary copy of block 66."""
    if name not in _SCENES:
        raise ValueError("Unsupported display scene")
    with tempfile.TemporaryDirectory(prefix="mmi-j285-") as directory:
        volume = Path(directory) / "66.img"
        volume.write_bytes(image("66"))
        data = _read_scene(volume, name)
        _counts(data)
        return data


def preview_scenes(root: Path):
    """Keep the original display package separate from the HTTP scene allowlist."""
    data = image("66")
    if hashlib.sha256(data).hexdigest() != ASSETS_SHA256:
        raise ValueError("Previews require the original 0088 data volume")
    volume = root / "assets.fat"
    volume.write_bytes(data)
    for name in PREVIEW_SCENES:
        graph = _read_scene(volume, name)
        _counts(graph)
        yield name, graph


def _adapter(root: Path, elf: bytes, ram: bytes, *, apollo: bool = False) -> list[str]:
    """Keep the original image clear of the option ROM and configure four cores."""
    if (hashlib.sha256(elf).hexdigest() !=
            "7e1ce3ec314849efd4b226e613faa0bc0a657fc906ff55f4a5937e12ea5bc618"
            or hashlib.sha256(ram).hexdigest() !=
            "8addeb04f4d9e613c29e55033336bcbf38fd2067d541064533ced1a868743f78"):
        raise ValueError("The memory layout is pinned to the original 0088 ELF and initrd")
    flags = ["-DJ285_APOLLO"] if apollo else []
    subprocess.run(["clang", "-target", "i386-unknown-none-elf", "-c", *flags,
                    _TOOLS / "mmi_j285_start.S", "-o", "boot.o"], cwd=root, check=True, timeout=15)
    subprocess.run(["ld.lld", "-m", "elf_i386", "--build-id=none", "--image-base=0x5ffff000",
                    "-Ttext", "0x60000000", "-e", "_start", "-o", "high.elf", "boot.o"],
                   cwd=root, check=True, timeout=15)
    # Both the 32-bit AP trampoline and _start_64 use CPUID(1).EBX >> 25.
    # Only the even APIC IDs select distinct load groups in this firmware.
    print("0088 Multiboot  high placement  original loader  no segment preload", flush=True)
    return [arg for cpu in (2, 4, 6)
            for arg in ("-device", f"max-x86_64-cpu,apic-id={cpu}")]


def _uart(root: Path) -> list[str]:
    """Use QEMU's optional TCG plugin interface to observe the MMIO UART."""
    include = Path(shutil.which("qemu-system-x86_64") or "/usr/bin/qemu").parent.parent / "include"
    header = include / "qemu-plugin.h"
    if (not header.exists() or not shutil.which("pkg-config")
            or "#define QEMU_PLUGIN_VERSION 7" not in header.read_text()):
        print("MMIO UART unavailable (requires QEMU plugin API 7 and glib headers)")
        return []
    flags = (["-dynamiclib", "-Wl,-undefined,dynamic_lookup"] if sys.platform == "darwin"
             else ["-shared"])
    try:
        glib = subprocess.check_output(["pkg-config", "--cflags", "glib-2.0"], text=True, timeout=5)
        subprocess.run(["clang", "-fPIC", "-O2", "-fvisibility=hidden", *flags, "-I", include,
                        *shlex.split(glib), "-o", "uart.so", _TOOLS / "mmi_j285_uart.c"],
                       cwd=root, check=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        print("MMIO UART unavailable (plugin build failed)")
        return []
    return ["-plugin", "./uart.so"]


def _activity(root: Path, instrumented: bool) -> bool:
    """Summarize private interrupt traces without retaining guest register dumps."""
    uart = root / "uart-screen"
    banner = None
    if uart.exists():
        output = uart.read_bytes()
        banner = re.search(rb"AppLoader v\d{1,2}\.\d{1,3}", output)
        print(f"MMIO UART  {len(output)} bytes  "
              f"{banner[0].decode('ascii') if banner else 'no loader banner'}")
    checkpoint = root / "loader-cores"
    cores = int(checkpoint.read_text()) if checkpoint.is_file() else 0
    if instrumented:
        indices = [str(c) for c in range(8) if cores & (1 << c)]
        print(f"0088 setup_image on CPU indices {','.join(indices) or 'unconfirmed'}  "
              f"kernel handoff={checkpoint.is_file()}")
    trace = root / "interrupts"
    contexts = set()
    user = False
    timers = 0
    if trace.exists():
        with trace.open("rb") as stream:
            for line in stream:
                if b": v=" in line:
                    user = b" cpl=3 " in line
                    timers += b": v=32 " in line
                elif user and (match := re.search(rb"\bCR3=([0-9a-fA-F]+)", line)):
                    contexts.add(int(match[1], 16))
                    user = False
    print(f"CPL3 page tables={len(contexts)}  vector 0x32={timers}  "
          "stage 2 and native display unverified")
    verified = not instrumented or (cores == 0x55 and banner is not None)
    return bool(verified and len(contexts) > 1 and timers)


def _boot(machine: str, direct: bool = False) -> None:
    """Probe the isolated first stage, optionally using the original PC loader."""
    if machine not in ("pc", "q35"):
        raise ValueError("Unsupported QEMU machine")
    elf, initrd, console = stage1()
    if console != "console=ttyS2,115200n8":
        raise ValueError("Unexpected stage 1 console")
    with tempfile.TemporaryDirectory(prefix="mmi-j285-boot-") as directory:
        root = Path(directory)
        (root / "stage.elf").write_bytes(elf)
        (root / "stage.initrd").write_bytes(initrd)
        serial = root / "ttyS2"
        devices = [] if direct else _adapter(root, elf, initrd)
        plugin = [] if direct else _uart(root)
        kernel = "stage.elf" if direct else "high.elf"
        topology = "2" if direct else "1,maxcpus=8,cores=4,threads=2,sockets=1"
        accelerator = "tcg,thread=single" if direct else "tcg,thread=multi"
        cpu = "max" if direct else "max,vendor=GenuineIntel"
        args = [
            "qemu-system-x86_64", "-name", "J285-0088", "-no-user-config",
            "-machine", machine, "-accel", accelerator, "-cpu", cpu, "-smp", topology,
            "-m", "2048", "-nodefaults", "-nic", "none", "-display", "none", "-no-reboot",
            "-monitor", "none", "-qmp", "stdio", "-serial", "null", "-serial", "null",
            "-serial", "file:ttyS2", "-kernel", kernel, "-initrd", "stage.initrd",
            "-append", console, "-d", "int", "-D", "interrupts", *devices, *plugin,
        ]
        print(f"QEMU x86_64 {machine}  {accelerator}  {2 if direct else 4} vCPU  "
              "2048 MiB  no network or disks", flush=True)
        with subprocess.Popen(args, cwd=root, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              text=True) as process:
            # Bound even the QMP handshake and reads if QEMU stops responding.
            watchdog = Timer(25, process.kill)
            watchdog.start()

            def query(command: str, **arguments: str):
                request = {"execute": command, "arguments": arguments}
                process.stdin.write(json.dumps(request) + "\n")
                process.stdin.flush()
                for line in process.stdout:
                    reply = json.loads(line)
                    if "return" in reply:
                        return reply["return"]
                    if "error" in reply:
                        raise RuntimeError(f"QMP rejected {command}")
                raise RuntimeError("QEMU closed the monitor")

            try:
                query("qmp_capabilities")
                if not direct:
                    cores = sorted(cpu["cpu-index"] for cpu in query("query-cpus-fast"))
                    if cores != [0, 2, 4, 6]:
                        raise RuntimeError(f"Unexpected CPU topology {cores}")
                start = time.monotonic()
                for seconds in (2, 10, 18):
                    try:
                        process.wait(timeout=max(0, seconds - (time.monotonic() - start)))
                        raise RuntimeError("QEMU exited before the last sample")
                    except subprocess.TimeoutExpired:
                        pass
                    status = query("query-status")["status"]
                    regs = query("human-monitor-command", **{"command-line": "info registers"})
                    ip = re.search(r"[ER]IP=([0-9A-Fa-f]+)", regs)
                    halt = re.search(r"HLT=([01])", regs)
                    print(f"{time.monotonic() - start:.1f}s  {status}  CPU0 "
                          f"IP={ip[1] if ip else '?'} HLT={halt[1] if halt else '?'}  "
                          f"ttyS2={serial.stat().st_size} bytes", flush=True)
                query("quit")
                process.wait(timeout=2)
                if process.returncode:
                    raise RuntimeError("QEMU exited with an error")
            finally:
                watchdog.cancel()
                if process.poll() is None:
                    process.kill()
                process.wait()
                watchdog.join()
                count = serial.stat().st_size if serial.exists() else "unavailable"
                print(f"QEMU exit={process.returncode}  ISA ttyS2={count} bytes")
                progress = _activity(root, bool(plugin))
            if not direct and not progress:
                raise RuntimeError("Loader and user-mode activity could not be verified")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--boot", choices=("pc", "q35"),
                        help="probe stage 1 for 18 seconds instead of listing assets")
    parser.add_argument("--direct", action="store_true",
                        help="compare against direct PC multiboot without the RAM adapter")
    args = parser.parse_args()
    if args.direct and not args.boot:
        parser.error("--direct requires --boot")
    if args.boot:
        try:
            _boot(args.boot, args.direct)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
            parser.exit(1, f"Boot probe failed: {error}\n")
        return
    elf, initrd, _ = stage1()
    print(f"60 ESO_BIN ABL IPK  ELF32={len(elf)}  eMMCboot={len(initrd)} bytes")
    print(f"60 SAMV71B program   {len(ethernet_firmware(initrd))} bytes")
    print(f"64 ESO_BIN IFS LZ4  FAT12={len(stage2())} bytes")
    with tempfile.TemporaryDirectory(prefix="mmi-j285-") as directory:
        volume = Path(directory) / "66.img"
        print(f"66 FAT12={volume.write_bytes(image('66'))} bytes")
        for name in _SCENES:
            data = _read_scene(volume, name)
            textures, meshes = _counts(data)
            print(f"{name}  ESEL={len(data)} bytes  textures={textures}  meshes={meshes}")


if __name__ == "__main__":
    main()
