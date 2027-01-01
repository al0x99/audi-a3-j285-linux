#!/usr/bin/env python3
"""Inspect or launch only the P3853 C3 IVI iAP2 child in a new IUSB cell."""
import argparse
from datetime import datetime, timezone
from functools import lru_cache
import hashlib
import json
import mmap
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import socket
import subprocess
import time

import smartphone
from assets import newc_entries, record
from bench import LINUX, LOCAL, save, sha256

VOLUMES = Path(os.environ.get("BENCH_VOLUMES", "/mnt/bench/volumes"))
KERNEL = LOCAL / "linux-jammy"
QEMU = LOCAL / "qemu-arm/qemu-system-aarch64"
RADIO = LOCAL / "paired/radio.cpio"
INIT = Path(__file__).with_name("iap2_init.sh")
NAME = "iap2connectionmanager"
APP = f"/opt/iap2/bin/{NAME}"
LAUNCHER = "/usr/bin/enforcer"
PARENT = "smartphone_integration/etc/smartphone_integrator.json"
EXPECTED = {
    KERNEL: "75b6003ed539bc2cd916f2a4a16585e40017c36ac47902bc8cc7e2b1a35f6dea",
    QEMU: "d189269bdb2906229bd03ae3d4aa074c6d0a6d14b258ffdd546cdc0878d5aecb",
    RADIO: "b73253e2ae054a04cfda8c927f17d082524d73564e4c1d1ed0279fd0b9c18370",
    **{VOLUMES / f"9_{k}_C3.img": v for k, v in smartphone.BODIES.items()},
}


def check(ok, detail):
    if not ok:
        raise ValueError(detail)


def utc():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def offline():
    cell = os.environ.get("A3_CELL", "")
    mounts = Path("/proc/self/mountinfo").read_text().splitlines()
    check(re.fullmatch(r"IUSB[0-9]{2,6}", cell) and any(
        line.split()[4] == str(Path.cwd()) and f" - overlay a3-{cell} " in line for line in mounts
    ), "Run via lab/cell exec in a fresh IUSB cell")
    check({n for _, n in socket.if_nameindex()} == {"lo"}, "Expected only loopback")
    return cell


def inspect_pc():
    # The laboratory supplies only the observer's static BusyBox.
    pc, busybox = [], b""
    with RADIO.open("rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as data:
        for path, start, size in newc_entries(data):
            if path == "bin/busybox":
                busybox = data[start:start + size]
            if path == "app/framework-native.json":
                rows = json.loads(data[start:start + size])["procs"]
                row, = (r for r in rows if r["id"] == 375)
                pc.append([row[k] for k in ("name", "node", "id")])
    check(pc and all(x == ["scon_audioProc", "mmx", 375] for x in pc), "Unexpected PC profile")
    check(hashlib.sha256(busybox).hexdigest() ==
          "0a41864f87a0737804f0f4a68a1cfa1ed22374f4f75a1be3eb376e2659ce1316", "Unknown BusyBox")
    return pc, busybox


def build(out, meta):
    root = smartphone.Volume(VOLUMES / "9_ivi_root_C3.img")
    opt = smartphone.Volume(VOLUMES / "9_opt_ivi_C3.img")
    pc, busybox = inspect_pc()
    rows = smartphone.clean(root.read("etc/eso/framework.json").decode())["procs"]
    route, = (r for r in rows if r["id"] == 375)
    check(route["name"] == NAME and route["node"] == "ivi" and route["exec"] is None
          and route["transport"]["comm"]["ivi"]["local"]["path"] == NAME, "Bad IVI 375")
    for number, name in ((280, "scon_audioProc"), (353, "smartphone_integrator")):
        row, = (r for r in rows if r["id"] == number)
        check(row["name"] == name and row["node"] == "ivi", f"Bad IVI {number}")
    parent = opt.read(PARENT)
    launch = smartphone.clean(parent.decode())["children"][NAME]
    profile = json.loads(root.read(f"etc/enforcer/{NAME}.json"))
    check(launch["path"] + "/" + launch["exec"] == profile["program"] == APP
          and launch["params"] == "" and launch["useEnforcer"] is True
          and profile["accessids"] == {"enabled": True, "setuid": 1125, "setgid": 1125}
          and profile["apparmor"]["enabled"] and profile["apparmor"]["file"] == "/etc/enforcer/apparmor/iap2",
          "Unexpected launcher profile")
    check(launch["envs"] == ["LD_LIBRARY_PATH=/opt/iap2/lib",
                             "IPL_CONFIG_DIR_IAP2CONNECTIONMANAGER=/opt/iap2/etc",
                             "IPL_CONFIG_DIR_EXTDEVCONFIG=/opt/iap2/etc"], "Unknown child environment")
    env = root.read("etc/rc.d/23_path_env").decode()
    common = re.findall(r'^\s*export (IPL_CONFIG_DIR|OEM|PROJECT|REGION|HMI_TYPE|CHIP_VENDOR|BUILD_MODE|PATH)="?([/\w.:_-]+)"?\s*$', env, re.M)
    check(len(common) == 8 and dict(common)["BUILD_MODE"] == "production", "Unknown IVI environment")
    meta.update(pc_375=pc, ivi=route, audio_id=280, parent_id=353, child=launch,
                parent_sha256=hashlib.sha256(parent).hexdigest(), environment=dict(common))
    folders = {"/"}
    files = {}

    def folder(path):
        if path not in folders:
            folder(posixpath.dirname(path))
            record(out, path[1:], 0o40755)
            folders.add(path)

    @lru_cache(maxsize=None)
    def source(path):
        v, rel = (opt, path[5:]) if path.startswith("/opt/") else (root, path[1:])
        return v.fs, v.fs.get_dir_entry_from_path(PurePosixPath(rel))

    @lru_cache(maxsize=None)
    def add(path):
        fs, entry = source(path)
        check(entry and (entry.type.is_regular or entry.type.is_symlink), f"Missing IVI file {path}")
        folder(posixpath.dirname(path))
        data = fs.read_link(entry) if entry.type.is_symlink else fs.read_file(entry)
        record(out, path[1:], entry.type.mode, data, entry.uid, entry.gid)
        if entry.type.is_symlink:
            target = posixpath.normpath(posixpath.join(posixpath.dirname(path), data.decode()))
            files[path] = {"link": target}
            return add(target)
        if path not in ("/etc/passwd", "/etc/group"):
            files[path] = {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
        return path, data

    @lru_cache(maxsize=None)
    def dynamic(path):
        _, blob = add(path)
        with os.fdopen(os.memfd_create("ivi-elf"), "wb") as file:
            file.write(blob)
            file.flush()
            fd = file.fileno()
            text = subprocess.check_output(["readelf", "-hldn", f"/proc/self/fd/{fd}"],
                                           pass_fds=(fd,), text=True, env=dict(os.environ, LC_ALL="C"))
        check(re.search(r"Machine:\s+AArch64", text), path)
        return text

    search = ["/opt/iap2/lib", *root.read("etc/ld.so.conf").decode().split()]
    meta.update(search=search, elf={}, files=files)
    # The tracing client and its configured native backend are loaded at runtime.
    tracing = smartphone.clean(root.read("etc/eso/tracing.json").decode())["client"]["default"]
    remote = tracing["backends"]["RemoteConnectBackend"]
    check(remote["enabled"] and remote["proc"] == "traceserverIVI", "Unexpected trace backend")
    meta["trace_backend"] = remote
    for exe in (LAUNCHER, APP, "/usr/lib/libtracing.so", "/usr/lib/tracingPlugins/libRemoteConnectBackend.so"):
        elf = dynamic(exe)
        loader = None
        if exe in (LAUNCHER, APP):
            loader = re.search(r"Requesting program interpreter:\s*([^\]]+)", elf)[1]
            check(add(loader)[0] == "/gpl/lib/ld-2.26.so", "Unexpected IVI loader")
        needed = r"\(NEEDED\).*?\[(.*?)\]"
        pending, resolved = [exe], {}
        while pending:
            for name in re.findall(needed, dynamic(pending.pop())):
                if name in resolved:
                    continue
                path = next((f"{d}/{name}" for d in search if source(f"{d}/{name}")[1]), None)
                check(path, f"Unresolved {exe} dependency: {name}")
                resolved[name] = add(path)[0]
                pending.append(resolved[name])
        meta["elf"][exe] = dict(loader=loader, build_id=re.search(r"Build ID: (\w+)", elf)[1],
                                needed=re.findall(needed, elf), resolved=resolved)
        print(exe, len(meta["elf"][exe]["needed"]), "direct,", len(resolved), "resolved by name")

    for path in ("/etc/ld.so.conf", "/etc/ld.so.cache", "/etc/hosts", "/etc/hostname", "/etc/nsswitch.conf",
                 "/etc/passwd", "/etc/group", "/gpl/lib/libnss_files.so.2", "/etc/enforcer/apparmor/iap2",
                 f"/etc/enforcer/{NAME}.json", "/etc/eso/framework.json", "/etc/eso/comm_access.json",
                 "/etc/eso/tracing.json", "/opt/iap2/etc/extdevconfig.json", f"/opt/iap2/etc/{NAME}.json"):
        add(path)
    for path in ("/bin", "/proc", "/dev", "/sys", "/tmp", "/run", "/var/log", "/var/appdata/tracing"):
        folder(path)
    record(out, "bin/busybox", 0o100755, busybox)
    record(out, "bin/sh", 0o120777, b"busybox")
    args = [f"{k}={v}" for k, v in common] + launch["envs"]
    script = INIT.read_bytes().replace(b"@ENV@", " ".join(args).encode()).replace(b"@APP@", APP.encode())
    subprocess.run(["sh", "-n"], input=script, check=True)
    record(out, "init", 0o100700, script)
    record(out, "TRAILER!!!", 0)
    out.flush()
    out.seek(0)
    meta["initrd_sha256"] = hashlib.file_digest(out, "sha256").hexdigest()
    out.seek(0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--boot", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    cell = offline()
    dest = LINUX / "ivi-usb" / ("boot" if args.boot else "inspect")
    dest.mkdir(parents=True, exist_ok=False)
    for path, expected in EXPECTED.items():
        check(sha256(path) == expected, str(path))
    meta = dict(cell=cell, utc=utc(), firmware="MHI3_ER_AU_P3853_8W0906961BA C3 index 9",
                inputs={str(p): h for p, h in EXPECTED.items()},
                sources={p.name: sha256(p) for p in (Path(__file__), INIT, Path(smartphone.__file__))})
    with os.fdopen(os.memfd_create("ivi-c3"), "w+b") as ram:
        build(ram, meta)
        filename = dest / "run.json"
        save(filename, meta)
        if not args.boot:
            return
        previous = json.loads((dest.parent / "inspect/run.json").read_bytes())
        check(previous["initrd_sha256"] == meta["initrd_sha256"], "Run the inspection on the same inputs")
        cmd = [str(QEMU), "-L", str(QEMU.parent), "-name", f"{cell}-IVI375", "-machine", "virt,accel=tcg",
               "-cpu", "max", "-smp", "2", "-m", "1024", "-nodefaults", "-nic", "none",
               "-display", "none", "-serial", "stdio", "-monitor", "none", "-no-reboot",
               "-kernel", str(KERNEL), "-initrd", f"/proc/{os.getpid()}/fd/{ram.fileno()}",
               "-append", "console=ttyAMA0 rdinit=/init quiet panic=1"]
        offline()
        start = time.monotonic()
        with (dest / "serial.log").open("xb") as log:
            meta.update(start_utc=utc(), command=cmd)
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, cwd=dest)
            meta.update(qemu_pid=proc.pid)
            try:
                save(filename, meta)
                proc.wait(timeout=100)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
                    meta.update(timeout=True)
                meta.update(exit_code=proc.returncode, end_utc=utc(), elapsed_s=round(time.monotonic()-start, 3))
                save(filename, meta)
        print(cell, proc.pid, meta["exit_code"], meta["elapsed_s"])
        serial = (dest / "serial.log").read_text(errors="replace")
        check(proc.returncode == 0 and "IVI done" in serial, "Incomplete guest")
        check(f"exe={APP} " in serial and "Uid:1125 Gid:1125 " in serial and
              "@/tmp/iap2connectionmanager" in serial and "alive_at_end=1" in serial,
              "Guest closed without the expected IVI socket and process, inspect serial.log")


if __name__ == "__main__":
    main()
