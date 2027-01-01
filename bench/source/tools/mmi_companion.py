# /// script
# requires-python = ">=3.12"
# dependencies = ["lz4==4.4.5", "PySquashfsImage==0.9.0", "unicorn==2.1.4"]
# ///
"""Run the P3853 armhf companion and AArch64 IVI audio services in a private VM."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import re
import threading
import struct
import subprocess
import tempfile
import sys
import time

import lz4.block
from PySquashfsImage import SquashFsImage

ROOT = Path(__file__).resolve().parents[1]
LOCAL = ROOT / ".local-mmi"
BASE = LOCAL / "backend/service.cpio"
CONFIG = "stdf/etc/config/production"
IMAGES = {
    "STDB": "c8e25df605adb572581564243229974b9d830dcee3dc910a3761c01467e385e9",
    "STDF": "ac31dc0fe22d2b647ac2971c599ae92ebedbf78065ee15956adf69bf1512a0d2",
}


def image(name):
    source = ROOT / f"firmware-extracted/Data/CP.{name}_20211129-1742/3/{name}.bin"
    data = source.read_bytes()
    if hashlib.sha256(data).hexdigest() != IMAGES[name]:
        raise ValueError(f"Unexpected P3853 {name} image")
    return data


def boot_files():
    # STDB contains two raw LZ4 blocks followed by an unrelated trailer.
    data = image("STDB")
    offset = 0x300004
    archive = bytearray()
    for _ in range(2):
        size, = struct.unpack_from("<I", data, offset)
        offset += 4
        archive.extend(lz4.block.decompress(data[offset:offset + size], uncompressed_size=8 << 20))
        offset += size
    # The 070703 variant carries a padding word after the name length.
    offset = 0
    while archive[offset:offset + 6] == b"070703":
        header = [int(archive[i:i + 8], 16) for i in range(offset + 6, offset + 126, 8)]
        mode, size, namesize, padding = header[1], header[8], header[13], header[14]
        offset += 126
        name = archive[offset:offset + namesize - 1].decode()
        if name == "TRAILER!!!":
            return
        start = ((offset + namesize + 3) & ~3) + padding
        if stat.S_ISREG(mode):
            yield name, archive[start:start + size]
        offset = (start + size + 3) & ~3
    raise ValueError("Incomplete P3853 STDB archive")


class BlockImage(SquashFsImage):
    # The firmware uses raw blocks. PySquashfsImage 0.9.0 defaults to LZ4 frames.
    def _get_compressor(self, compression_id):
        if compression_id != 5:
            raise ValueError("Expected LZ4 SquashFS")
        return self

    @staticmethod
    def uncompress(src, size, outsize):
        return lz4.block.decompress(src, uncompressed_size=131072)


def build(work, radio=False, navigation=False, audio=False):
    root = work / "root"
    root.mkdir()

    def write(name, data, mode=0o644):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        path.chmod(mode)

    # All output paths are fixed here. Do not copy the boot filesystem or follow its links.
    wanted = {"bin/procman", "bin/SoundCube", "usr/lib/libc.so", "usr/lib/libstdc++.so.6.0.24",
              "lib/libXSAL.so", "lib/libDebugTrace.so", "lib/libTSD.so", "lib/libgcc_s.so.1",
              "lib/libUtilities.so", "lib/libsmClient.so", "lib/libz.so.1.2.11"}
    if radio:
        wanted.update({"bin/ECD", "bin/StartupManager", "bin/SystemManager", "lib/libsmCoreAPI.so", "lib/libsmCICatalog.so", "lib/libXMLLib.so"})
    for name, data in boot_files():
        if radio and name == "etc/SystemManager/SystemManager.xml":
            write(name, data)
        if name in wanted:
            write("cp32/" + Path(name).name, data, 0o755)
            wanted.remove(name)
    if wanted:
        raise ValueError(f"Missing STDB files: {sorted(wanted)}")
    with BlockImage.from_bytes(image("STDF")[0x80000:]) as fs:
        if radio:
            for name in ("DSIBridge", "TunerManager", "DsiAsiWrapper", "PersistenceManager", "DiagCustClient", "DiagRouter"):
                write("stdf/bin/" + name, fs.select("/bin/" + name).read_bytes(), 0o755)
            for item in fs:
                if item.is_file and item.path.startswith(("/etc/Audio_Configuration/", "/etc/TunerManager/")) and item.path.endswith(".xml"):
                    write("stdf" + item.path, item.read_bytes())
            for path, soname in {
                "usr/lib/libssp.so.0.0.0": "libssp.so.0", "usr/lib/libtracing.so": "libtracing.so",
                "lib/libDCC.so": "libDCC.so", "lib/libList.so": "libList.so",
                "usr/lib/libicuuc.so.67.1": "libicuuc.so.67", "usr/lib/libicudata.so.67.1": "libicudata.so.67",
                "usr/lib/libunwind.so.8.0.1": "libunwind.so.8", "usr/lib/liblzma.so.5.2.3": "liblzma.so.5",
                "usr/lib/libpng16.so.16.31.0": "libpng16.so.16", "usr/lib/libjpeg.so.62.3.0": "libjpeg.so.62",
                "usr/lib/libcrypto.so.1.1": "libcrypto.so.1.1",
                "usr/lib/libsqlite3.so.0.8.6": "libsqlite3.so.0",
            }.items():
                write("cp32/" + soname, fs.select("/" + path).read_bytes())
        for name in ("ASIBridge", "AudioRouter", "SoundController"):
            write("stdf/bin/" + name, fs.select("/bin/" + name).read_bytes(), 0o755)
        for name in ("comm", "iplutil", "osal", "iplcommon", "dsicommon"):
            path = f"/usr/lib/lib{name}.so"
            write("stdf" + path, fs.select(path).read_bytes())
        for name in ("framework", "comm_access", "tracing"):
            path = f"/etc/config/production/{name}.json"
            write("stdf" + path, fs.select(path).read_bytes())

    # Use the same local COMM transport as the PC bench. Keep each side's own
    # access rules and scheduling settings, including the CP's thread priorities.
    profile = "native" if navigation else "local"
    host = json.loads(subprocess.check_output(["bsdtar", "-xOf", BASE, f"./app/framework-{profile}.json"]))
    companion = json.loads((root / CONFIG / "framework.json").read_bytes())
    bridge, = (p for p in companion["procs"] if p["id"] == 400 and p["name"] == "ASIBridge")
    if any(p["id"] == 400 for p in host["procs"]):
        raise ValueError("Duplicate ASIBridge process")
    bridge.update(node="mmx", exec="/stdf/bin/ASIBridge", transport={"comm": {"mmx": {"local": {"path": "ASIBridge"}}}})
    host["procs"].append(bridge)
    if radio:
        dsi, = (p for p in companion["procs"] if p["id"] == 401 and p["name"] == "DSIBridge")
        if any(p["id"] == 401 for p in host["procs"]):
            raise ValueError("Duplicate DSIBridge process")
        dsi.update(node="mmx", exec="/stdf/bin/DSIBridge", transport={"comm": {"mmx": {"local": {"path": "DSIBridge"}}}})
        host["procs"].append(dsi)
    rcc = navigation or (radio and os.environ.get("MMI_RADIO_RCC") == "1")
    if rcc:
        backend, = (p for p in host["procs"] if p["id"] == 360 and p["name"] == "rccpersistencebackend")
        backend.update(exec="/usr/bin/rccpersistencebackend",
                       transport={"comm": {"mmx": {"local": {"path": "rccpersistencebackend"}}}})
    write("app/config/framework.json", json.dumps(host).encode())
    host["comm_settings"] = companion["comm_settings"]
    write(CONFIG + "/framework.json", json.dumps(host).encode())
    trace = json.loads((root / CONFIG / "tracing.json").read_bytes())
    levels = {"channel": {"*": "info"}}
    trace["client"]["default"].update(levels=levels, backends={"ConsoleBackend": {"enabled": True, "levels": levels}})
    for folder in ("app/config", CONFIG):
        write(folder + "/tracing.json", json.dumps(trace).encode())
    if radio and os.environ.get("MMI_EASYLINK") == "1":
        module = BASE.parent / "mmi_easylink.ko"
        if not module.is_file():
            raise SystemExit("Build .local-mmi/backend/mmi_easylink.ko with tools/easylink/build.sh first")
        write("mmi_easylink.ko", module.read_bytes())
        subprocess.run(["go", "build", "-p", "2", "-o", root / "rx-probe", ROOT / "tools/easylink/probe.go"],
                       env=dict(os.environ, GOPROXY="off", GOTOOLCHAIN="local", GOOS="linux",
                                GOARCH="arm", GOARM="7", CGO_ENABLED="0"), check=True)
        (root / "rx-probe").chmod(0o755)
    write("init", Path(__file__).with_suffix(".sh").read_bytes(), 0o755)
    paths = sorted(root.rglob("*"))
    for path in paths:
        if path.is_dir():
            path.chmod(0o755)
    archive = work / "companion.cpio"
    if navigation:
        subprocess.run([os.environ.get("MMI_PYTHON", "python3"), Path(__file__).with_name("mmi_native.py"), archive],
                       env=dict(os.environ, MMI_NAV_WATCH="1"), check=True)
    elif audio:
        import mmi_tone
        mmi_tone.prepare(work)
        mmi_tone.add_stereo(work)
        (work / "tone.cpio").replace(archive)
    else:
        shutil.copyfile(BASE, archive)
    with archive.open("ab") as out:
        names = "".join(str(path.relative_to(root)) + "\n" for path in paths)
        subprocess.run(["cpio", "-o", "--format", "newc", "-R", "0:0"], input=names.encode(),
                       cwd=root, stdout=out, check=True)
        if rcc:
            # TFFS is installed in the native bench interpreter, separate from the CP tools.
            subprocess.run([os.environ.get("MMI_PYTHON", "python3"), Path(__file__).with_name("mmi_rstp.py"),
                            "--append-runtime"], stdout=out, check=True)
    return archive


def connected_guest(command, work, timeout):
    from mmi_mailbox import create_bus, notify
    bus = create_bus(work)
    lines = []
    counts = [0, 0, 0]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as vm:
        timer = threading.Timer(timeout, vm.kill)
        timer.start()
        try:
            for raw in vm.stdout:
                line = raw.decode(errors="replace").strip()
                if line.startswith("Companion | "):
                    lines.append(line)
                    print(line, flush=True)
                match = re.fullmatch(r"MBX ([12]) ([0-9]{1,9})", line)
                if match:
                    ipu, seq = map(int, match.groups())
                    if seq != counts[ipu] + 1:
                        raise ValueError("Nonsequential EasyLink notification")
                    notify(bus, ipu, seq)
                    counts[ipu] = seq
                    vm.stdin.write(f"{ipu} {seq}\n".encode())
                    vm.stdin.flush()
            if vm.wait():
                raise RuntimeError("EasyLink guest failed")
        finally:
            timer.cancel()
            if vm.poll() is None:
                vm.kill()
    print(f"Companion | mailbox receipts IPU1={counts[1]} IPU2={counts[2]}")
    mandatory = {"Companion | ARM32 RX preflight passed and queues reset",
                 "Companion | ECD running", "Companion | mailbox relay snapshot complete"}
    if not mandatory.issubset(lines) or any("EasyLink_get()returned" in line for line in lines):
        raise SystemExit("EasyLink client did not pass the queue checks")
    for ipu in (1, 2):
        seq = counts[ipu]
        tx = f"Companion | HiSIP_MPU_to_IPU{ipu}_Queue 1 1 {seq} 0 {seq} 0"
        rx = f"Companion | HiSIP_IPU{ipu}_to_MPU_Queue 1 1 0 0 0 "
        if not seq or tx not in lines or not any(line.startswith(rx) and int(line[len(rx):]) > 0 for line in lines):
            raise SystemExit(f"Incomplete EasyLink transport on IPU{ipu}")
    print("Companion | EasyLink transport verified, no application response simulated")
    return lines


def main():
    radio = sys.argv[1:] == ["--radio"]
    if sys.argv[1:] and not radio:
        raise SystemExit("Usage: mmi_companion.py [--radio]")
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix="companion.", dir=BASE.parent) as temp:
        navigation = radio and os.environ.get("MMI_RADIO_NAV") == "1"
        audio = radio and os.environ.get("MMI_RADIO_AUDIO") == "1"
        if audio and navigation:
            raise SystemExit("Select one diagnostic profile, audio or navigation")
        archive = build(Path(temp), radio, navigation, audio)
        command = [
            "qemu-system-aarch64", "-name", "P3853-Companion", "-machine", "virt,accel=tcg",
            "-cpu", "max", "-smp", "2", "-m", "4096" if navigation or audio else "2048", "-nodefaults", "-nic", "none",
            "-monitor", "none", "-display", "none", "-serial", "stdio", "-no-reboot",
            "-kernel", LOCAL / "linux-jammy", "-initrd", archive, "-append",
            f"console=ttyAMA0 rdinit=/init quiet panic=1 mmi_epoch={int(time.time())}",
        ]
        if audio:
            raw = Path(temp) / "stereo.raw.wav"
            command += ["-device", "ES1370,audiodev=pcm", "-audiodev",
                        f"wav,id=pcm,path={raw},out.frequency=44100,out.channels=2,out.format=s16"]
        timeout = 300 if navigation or audio else 180 if radio else 90
        if radio and os.environ.get("MMI_EASYLINK") == "1":
            lines = connected_guest(command, Path(temp), timeout)
        else:
            vm = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, timeout=timeout, check=True)
            lines = vm.stdout.decode(errors="replace").splitlines()
            for line in lines:
                if line.startswith("Companion | "):
                    print(line)
        if audio:
            import mmi_tone
            if "Companion | WavePlayer playback complete" not in lines:
                raise SystemExit("Unconfirmed WavePlayer playback")
            if not any(line.startswith("Companion | client RadioProbe ") for line in lines):
                raise SystemExit("Missing tuner probe result")
            if "Companion | client RadioProbe FAILED" in lines:
                raise SystemExit("Tuner probe failed")
            mmi_tone.verify_recording(Path(temp), raw, 0, "radio-stereo.wav", (440, 660), 0.6)
            (Path(temp) / "radio-stereo.wav").replace(BASE.parent / "radio-stereo.wav")
        if "Companion | initial routes received" not in lines:
            raise SystemExit("Companion did not confirm the routing exchange")
        if radio and "Companion | DSIBridge (401) connected to broker (100)" not in lines:
            raise SystemExit("No DSIBridge connection confirmed")
        if navigation and "Companion | HERE connected to 104" not in lines:
            raise SystemExit("HERE connection to persistence not confirmed")
        if radio and (navigation or os.environ.get("MMI_RADIO_RCC") == "1"):
            required = {f"Companion | RCC connected to {target}" for target in (100, 104, 400)}
            required.add("Companion | RCC registered Persistence Backend ASI")
            if required.difference(lines):
                raise SystemExit("Incomplete RCC service registration or connection")
        if "Companion | process stopped" in lines:
            raise SystemExit(2)


if __name__ == "__main__":
    main()
