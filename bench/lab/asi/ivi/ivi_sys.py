#!/usr/bin/env python3
"""P3853 C3 IVI and SYS guests on a private, unnamed socket pair. No host networking."""
import argparse
from contextlib import ExitStack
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

import iap2_probe as base
from assets import newc_entries, record
from bench import LINUX, save, sha256
from iap2_probe import check, utc
from smartphone import Volume, clean

HERE = Path(__file__).parent
SCRIPT = HERE / "ivi_sys_init.sh"
SYS = base.VOLUMES / "9_sys_root_C3.img"
INPUTS = {**base.EXPECTED, SYS: "91c660da87b2042ce691d20b6b394c4616fd3e0bd529ea4f300fae746e6676ab"}
IVI_CONTROL = "56463f9bc80328732d3fea8a9abb0b6bf920116cd4ed665e9ad2abe0c2252f2b"
BROKER = "/usr/bin/broker"
PAIR = ("sys", "ivi")


def settings(system):
    profile = json.loads(system.read("etc/enforcer/broker.json"))
    check(profile["program"] == BROKER and profile["accessids"] == {
        "enabled": True, "setuid": 1010, "setgid": 1010} and profile["apparmor"]["enabled"]
        and profile["apparmor"]["file"] == "/etc/enforcer/apparmor/broker", "Bad SYS broker profile")
    boot = system.read("sbin/init").decode().splitlines()
    check(boot[155] == "/usr/bin/enforcerd &" and boot[218] == 'echo "/usr/bin/broker" >/tmp/enforcerd'
          and boot[209] == "/sbin/ifconfig xenbr0 10.0.0.131 netmask 255.255.255.192", "SYS startup changed")
    env = dict(re.findall(r'^export (IPL_CONFIG_DIR|IPL_CONFIG_FILE_POPUPCONF|OEM|REGION|HMI_TYPE|CHIP_VENDOR|BUILD_MODE)="?([/\w.:_-]+)"?$',
                          "\n".join(boot[133:147]), re.M))
    check(len(env) == 7 and env["BUILD_MODE"] == "production", "Bad SYS environment")
    iviroot = Volume(base.VOLUMES / "9_ivi_root_C3.img")
    for vol in (system, iviroot):
        fw = clean(vol.read("etc/eso/framework.json").decode())
        broker, = (r for r in fw["procs"] if r["id"] == 100)
        route = broker["transport"]["comm"]
        check(broker["exec"] == BROKER and broker["node"] == "sys" and route["ivi"]["tcpip"]["port"] == 21100
              and route["sys"]["local"]["path"] == "broker", "Unexpected broker")
        for node, peer, ip in (("sys", "ivi", "10.0.0.131"), ("ivi", "sys", "10.0.0.130")):
            link = fw["nodes"][node]["transport"]["comm"][peer]
            check(link["mode"] == "tcpip" and link["tcpip"]["address"] == ip
                  and link["tcpip"]["framing"] == "etf" and link["serializer"] == "BE", node)
    return dict(environment=env, broker=broker, watchdog=clean(system.read("etc/eso/broker.json").decode())["watchdog"],
                init_sha256=hashlib.sha256(system.read("sbin/init")).hexdigest())


def system_image(volume, image, meta):
    """Keep the original SYS loader, libraries, permissions, profiles and symbolic links in RAM."""
    folders, files = {"/"}, {}
    search = volume.read("etc/ld.so.conf").decode().split()
    check(search == ["/lib", "/usr/lib", "/gpl/lib"], "Unexpected SYS library path")

    def folder(path):
        if path not in folders:
            folder(posixpath.dirname(path))
            record(image, path[1:], 0o40755)
            folders.add(path)

    def entry(path):
        return volume.fs.get_dir_entry_from_path(PurePosixPath(path[1:]))

    def put(path):
        if path in files:
            return
        item = entry(path)
        check(item and (item.type.is_regular or item.type.is_symlink), path)
        folder(posixpath.dirname(path))
        data = volume.fs.read_link(item) if item.type.is_symlink else volume.fs.read_file(item)
        record(image, path[1:], item.type.mode, data, item.uid, item.gid)
        if item.type.is_symlink:
            target = posixpath.normpath(posixpath.join(posixpath.dirname(path), data.decode()))
            files[path] = {"link": target}
            put(target)
            return
        if path in ("/etc/passwd", "/etc/group"):
            return
        files[path] = {"sha256": hashlib.sha256(data).hexdigest()}
        if data[:4] != b"\x7fELF":
            return
        with os.fdopen(os.memfd_create("sys-elf"), "wb") as file:
            file.write(data)
            file.flush()
            fd = file.fileno()
            text = subprocess.check_output(["readelf", "-hld", f"/proc/self/fd/{fd}"],
                                           pass_fds=(fd,), text=True, env=dict(os.environ, LC_ALL="C"))
        check(re.search(r"Machine:\s+AArch64", text), path)
        if path.startswith("/usr/bin/"):
            check("Requesting program interpreter: /lib/ld-linux-aarch64.so.1" in text, path)
        files[path]["needed"] = re.findall(r"\(NEEDED\).*?\[(.*?)\]", text)
        for name in files[path]["needed"]:
            target = next((f"{d}/{name}" for d in search if entry(f"{d}/{name}")), None)
            check(target, f"SYS dependency missing: {name}")
            put(target)

    for path in ("/bin", "/proc", "/dev", "/sys", "/tmp", "/run", "/var/log", "/var/appdata/tracing"):
        folder(path)
    for path in (BROKER, "/usr/bin/enforcerd", "/usr/bin/enforcer", "/lib/ld-linux-aarch64.so.1",
                 "/usr/lib/libtracing.so", "/usr/lib/tracingPlugins/libRemoteConnectBackend.so",
                 "/etc/ld.so.conf", "/etc/ld.so.cache", "/etc/hosts", "/etc/hostname", "/etc/nsswitch.conf",
                 "/etc/passwd", "/etc/group", "/gpl/lib/libnss_files.so.2", "/etc/enforcer/apparmor/broker",
                 "/etc/enforcer/broker.json", "/etc/eso/framework.json", "/etc/eso/comm_access.json",
                 "/etc/eso/broker.json", "/etc/eso/tracing.json"):
        put(path)
    check(files[BROKER]["sha256"] == "cec8d256ac56cc453c4550be3f1779e4ba4aca25fa0eb8f3252b48a253003b0e",
          "Unexpected SYS broker")
    meta["files"] = files
    _, busybox = base.inspect_pc()
    record(image, "bin/busybox", 0o100755, busybox)
    record(image, "bin/sh", 0o120777, b"busybox")


def prepare(stack, dest):
    for path, digest in INPUTS.items():
        check(sha256(path) == digest, str(path))
    system = Volume(SYS)
    modules = {}
    with base.RADIO.open("rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as ram:
        for path, start, size in newc_entries(ram):
            name = Path(path).name
            if path.startswith("modules/") and name in ("failover.ko", "net_failover.ko", "virtio_net.ko"):
                blob = ram[start:start + size]
                check(b"vermagic=5.15.0-217-generic SMP mod_unload modversions aarch64" in blob, name)
                modules[name] = blob
    check(len(modules) == 3, "Missing laboratory network driver")
    meta = dict(cell=base.offline(), utc=utc(), firmware="MHI3_ER_AU_P3853_8W0906961BA C3 index 9",
                inputs={str(path): digest for path, digest in INPUTS.items()}, sys=settings(system), ivi={},
                modules={name: hashlib.sha256(blob).hexdigest() for name, blob in modules.items()},
                sources={f.name: sha256(f) for f in (Path(__file__), SCRIPT, Path(base.__file__),
                                                      base.INIT, Path(base.smartphone.__file__))})
    images = {}
    for node in PAIR:
        image = stack.enter_context(os.fdopen(os.memfd_create(node), "w+b"))
        if node == "sys":
            system_image(system, image, meta[node])
        else:
            base.build(image, meta[node])
            check(meta[node]["initrd_sha256"] == IVI_CONTROL, "IUSB01 control mismatch")
            image.seek(0, os.SEEK_END)
        ip = "10.0.0.131" if node == "sys" else "10.0.0.130"
        env = " ".join(f"{key}={value}" for key, value in meta["sys"]["environment"].items())
        shell = SCRIPT.read_text().replace("@NODE@", node).replace("@IP@", ip).replace("@ENV@", env)
        subprocess.run(["sh", "-n"], input=shell, text=True, check=True)
        for name, blob in modules.items():
            record(image, name, 0o100400, blob)
        record(image, "pair", 0o100700, shell.encode())
        record(image, "TRAILER!!!", 0)
        image.seek(0)
        meta[node]["pair_sha256"] = hashlib.file_digest(image, "sha256").hexdigest()
        image.seek(0)
        images[node] = image
        print(node, meta[node]["pair_sha256"], flush=True)
    save(dest / "run.json", meta)
    return meta, images


def verify(dest):
    """Match both ends of a stable connection by the owning processes, without any traffic capture."""
    meta = json.loads((dest / "run.json").read_bytes())
    check(meta["ivi"]["initrd_sha256"] == IVI_CONTROL, "IVI baseline mismatch")
    peers = []
    for node, exe, uid in (("sys", BROKER, 1010), ("ivi", base.APP, 1125)):
        log = (dest / f"{node}.log").read_text(errors="replace")
        check(meta[node]["exit_code"] == 0 and "Power down" in log, f"{node} incomplete")
        hashes = re.findall(r"^([0-9a-f]{64})  (/\S+)$", log, re.M)
        check(len(hashes) == (6 if node == "sys" else 5) and
              all(meta[node]["files"][path]["sha256"] == value for value, path in hashes), f"{node} stock files")
        ident = rf"PAIR {node} t=[\d.]+ pid=(\d+) exe={exe} .*Uid:{uid} Gid:{uid} .*profile={exe} \(enforce\)"
        pid, = set(re.findall(ident, log))
        pattern = rf"PAIR {node} tcp pid={pid} fd=(\d+) inode=(\d+) local=(\S+) peer=(\S+) state=01"
        samples = re.findall(pattern, log)
        check(len(samples) >= 2 and len(set(samples)) == 1, f"{node} connection missing or changed")
        fd, inode, local, peer = samples[0]
        peers.append((local, peer))
        print(node, "PID", pid, "fd", fd, "inode", inode, "ESTABLISHED", local, peer, "samples", len(samples))
    check(peers[0] == peers[1][::-1] and peers[0][0] == "8300000A:526C"
          and peers[0][1].startswith("8200000A:"), "Guest endpoints do not match")
    check("@/tmp/iap2connectionmanager flags=00010000" in log and "sys_listen -> 0x0" in log
          and "alive_at_end=1" in log and "IVI done" in log, "IVI service stopped")
    print("IVI client port", int(peers[1][0].split(":")[1], 16), "-> SYS 21100. Matching application-owned sockets.")


def run(dest, meta, images):
    # Each QEMU inherits exactly one end. The parent never reads or writes network data.
    endpoints = dict(zip(PAIR, socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)))
    guests = {}
    started = time.monotonic()
    try:
        for node in PAIR:
            if node == "ivi":
                deadline = started + 40
                while time.monotonic() < deadline:
                    log = (dest / "sys.log").read_text(errors="replace")
                    if "state=0A" in log and "profile=/usr/bin/broker (enforce)" in log:
                        break
                    check(guests["sys"].poll() is None, "SYS stopped before broker readiness")
                    time.sleep(0.25)
                else:
                    raise TimeoutError("SYS broker did not listen with its original AppArmor profile")
            wire = endpoints[node]
            check(base.offline() == meta["cell"], "Cell changed")
            mac = "02:00:00:00:00:01" if node == "sys" else "02:00:00:00:00:02"
            cmd = [str(base.QEMU), "-L", str(base.QEMU.parent), "-name", f"{meta['cell']}-{node}",
                   "-machine", "virt,accel=tcg", "-cpu", "max", "-smp", "2", "-m", "1024", "-nodefaults",
                   "-netdev", f"socket,id=pair,fd={wire.fileno()}", "-device", f"virtio-net-device,netdev=pair,mac={mac}",
                   "-display", "none", "-serial", "stdio", "-monitor", "none", "-no-reboot", "-kernel", str(base.KERNEL),
                   "-initrd", f"/proc/{os.getpid()}/fd/{images[node].fileno()}", "-append",
                   "console=ttyAMA0 rdinit=/pair quiet panic=1"]
            meta[node].update(start_utc=utc(), command=cmd)
            with (dest / f"{node}.log").open("xb") as log:
                proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                        cwd=dest, pass_fds=(wire.fileno(),))
            wire.close()
            guests[node] = proc
            meta[node]["qemu_pid"] = proc.pid
            save(dest / "run.json", meta)
        while time.monotonic() - started < 130:
            for node, proc in guests.items():
                if proc.poll() is not None and "end_utc" not in meta[node]:
                    meta[node].update(end_utc=utc(), exit_code=proc.returncode)
            if all("end_utc" in meta[n] for n in PAIR):
                break
            time.sleep(0.2)
    finally:
        for wire in endpoints.values():
            wire.close()
        for node, proc in guests.items():
            if proc.poll() is None:
                proc.kill()
                proc.wait()
                meta[node].update(end_utc=utc(), forced_stop=True)
            meta[node].setdefault("end_utc", utc())
            meta[node]["exit_code"] = proc.returncode
        meta["closed_utc"] = utc()
        save(dest / "run.json", meta)
    verify(dest)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--boot", action="store_true")
    mode.add_argument("--verify", type=Path, help="Read archived results, without starting guests")
    args = parser.parse_args()
    if args.verify:
        verify(args.verify)
        return
    check(base.offline() != "IUSB01", "Preserve IUSB01")
    os.umask(0o077)
    dest = LINUX / "ivi-sys" / ("boot" if args.boot else "inspect")
    dest.mkdir(parents=True, exist_ok=False)
    with ExitStack() as stack:
        meta, images = prepare(stack, dest)
        if args.boot:
            prior = json.loads((dest.parent / "inspect/run.json").read_bytes())
            check(all(prior[n]["pair_sha256"] == meta[n]["pair_sha256"] for n in PAIR), "Preflight mismatch")
            run(dest, meta, images)


if __name__ == "__main__":
    main()
