"""Isolated RSTP transport tests and a PC display peer for the P3853 MMI."""
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from mmi_native import entry, libraries, volume
from mmi_mcp import DisplayImage
from mmi_ramdisk import LOCAL, record

SOURCE = Path(__file__).resolve()
PANEL = LOCAL / "backend/cluster.sock"
LINK = re.compile(r"FPK link elapsed=(\d+)s beats=(\d+) data=(\d+) changes=(\d+)")
DISPLAY = re.compile(r"FPK display state=(\d+) context=(\d+) view=(\d+) sync=(true|false) focus=(\d+) "
                     r"sent=(\d+) answered=(\d+) observed=(\d+)")


def append_runtime(out):
    with volume("root_sys", "sys_root", 0xF9C6500D) as fs:
        for path, mode in [("usr/bin/rstp", 0o100755), ("usr/bin/rccpersistencebackend", 0o100755), ("etc/rstp.json", 0o100644), ("etc/persistence_mapping.json", 0o100644)]:
            record(out, path, mode, fs.read_file(entry(fs, path)))
        for name, target in (("libfwext.so.1.0", "libfwext.so.1.0.0"), ("libfmt.so.5.3", "libfmt.so.5.3.0"),
                             ("libcrypto.so.1.1", "libcrypto.so.1.1")):
            record(out, "usr/lib/" + name, 0o100644, fs.read_file(entry(fs, "usr/lib/" + target)))


def append_fpk(out):
    with volume("root_ivi", "ivi_root", 0x7F5FCFCA) as fs:
        record(out, "opt/audilib", 0o40755)
        libraries(out, fs)
        for path in ("usr/bin/rstp", "usr/bin/mibkombisync2service",
                     "etc/rstp.json", "etc/eso/fpk2mib.json"):
            mode = 0o100755 if path.startswith("usr/bin/") else 0o100644
            record(out, path, mode, fs.read_file(entry(fs, path)))


def receiver_runtime(out):
    # Copy only the guest loader, BusyBox and RSTP. The installed ramdisks
    # suffice even after the temporary TFFS images have been removed.
    for path in ("bin", "dev", "proc", "sys", "tmp", "etc", "run", "var", "var/run",
                 "lib", "lib/aarch64-linux-gnu", "usr", "usr/bin", "usr/lib", "usr/lib/aarch64-linux-gnu"):
        record(out, path, 0o40755)
    record(out, "TRAILER!!!", 0)
    files = ("bin/sh", "bin/busybox", "etc/passwd", "etc/group", "lib/ld-linux-aarch64.so.1",
             "lib/aarch64-linux-gnu/ld-linux-aarch64.so.1", "lib/aarch64-linux-gnu/libc.so.6",
             "lib/aarch64-linux-gnu/libgcc_s.so.1", "lib/aarch64-linux-gnu/libm.so.6",
             "usr/lib/aarch64-linux-gnu/libstdc++.so.6*")
    out.flush()
    subprocess.run(["bsdtar", "-cf", "-", "--format=newc", *("--include=./" + p for p in files),
                    "@" + str(LOCAL / "backend/full.cpio")], stdout=out, check=True)
    for name in ("usr/bin/rstp", "etc/rstp.json"):
        data = subprocess.check_output(["bsdtar", "-xOf", LOCAL / "ivi.cpio", name])
        record(out, name, 0o100755 if name.startswith("usr/") else 0o100644, data)


def build(work, fpk=False, receiver=False):
    env = dict(os.environ, GOPROXY="off", GOTOOLCHAIN="local", GOOS="linux",
               GOARCH="arm64", CGO_ENABLED="0")
    subprocess.run(["go", "build", "-p", "2", "-o", "relay", SOURCE.with_suffix(".go")],
                   check=True, env=env, cwd=work)
    with (work / "vm.cpio").open("wb") as out:
        if receiver:
            receiver_runtime(out)
        else:
            with (LOCAL / "backend/service.cpio").open("rb") as src:
                shutil.copyfileobj(src, out)
            if fpk:
                append_fpk(out)
            else:
                append_runtime(out)
        record(out, "init", 0o100755, SOURCE.with_suffix(".sh").read_bytes())
        record(out, "relay", 0o100755, (work / "relay").read_bytes())
        record(out, "TRAILER!!!", 0)


def verify(log, fpk=False, silent=False):
    lines = log.splitlines()
    if "Kernel panic" in log or "Initramfs unpacking failed" in log:
        raise SystemExit("RSTP diagnostic guest failed to boot or panicked")
    if fpk:
        print("FPK transport only, no J285. Sender:", "silent control" if silent else "MMI KombiSync")
    for line in lines:
        if line.startswith(("bytes after INIT", "RSTP ", "final bytes", "endpoint ")):
            print(line)
    expected = {"RSTP observation complete", "RSTP handshake confirmed",
                "RSTP idle channel confirmed", "RSTP broker running"}
    expected.add("RSTP KombiSync socket connected" if fpk else "RSTP backend connected to broker")
    expected.add("RSTP FPK silent sender connected" if silent else "RSTP backend running")
    channels = ("kombisync",) if fpk else ("echo05", "persistence")
    expected.update(f"RSTP {ch} {i} match true <nil>"
                    for ch in channels for i in range(2))
    if expected.difference(lines) or len(set(re.findall(r"endpoint (\d+) running", log))) != 2:
        missing = sorted(expected.difference(lines))
        raise SystemExit("RSTP transport test incomplete: " + (", ".join(missing) or "missing endpoint"))
    if silent:
        if re.findall(r"^RSTP backend bytes received (\d+)$", log, re.M) != ["0"]:
            raise SystemExit("Unexpected traffic in FPK control")
    elif not re.search(r"^RSTP backend bytes received [1-9][0-9]*$", log, re.M):
        raise SystemExit("No backend traffic received")
    if {"RSTP mapping parse error", "RSTP backend connection error"}.intersection(lines):
        raise SystemExit("Backend reported an error")


def guest(name, memory, image, options, *devices):
    if isinstance(image, DisplayImage):
        # Leave room in the initramfs for the private graphics runtime.
        image, memory = image.path, max(memory, 5632)
        options += " fbcon=nodefer"
        devices = (*devices, "-device", "virtio-gpu-pci,xres=1540,yres=720")
    return [
        "qemu-system-aarch64", "-name", name, "-machine", "virt,accel=hvf",
        "-cpu", "host", "-smp", "2", "-m", str(memory), "-nodefaults", "-serial", "stdio",
        "-monitor", "none", "-display", "none", *devices, "-no-reboot",
        "-kernel", LOCAL / "linux-jammy", "-initrd", image,
        "-append", "console=ttyAMA0 rdinit=/init quiet panic=1 " + options,
    ]


@contextmanager
def running(command, work, log, controls=False, *, capture_stderr=False):
    with log.open("wb") as out, subprocess.Popen(
            command, cwd=work, stdin=subprocess.PIPE if controls else subprocess.DEVNULL, stdout=out,
            stderr=subprocess.STDOUT if capture_stderr else None) as proc:
        try:
            yield proc
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


def completed_lines(stream):
    while True:
        start = stream.tell()
        line = stream.readline()
        if not line.endswith(b"\n"):
            stream.seek(start)
            return
        yield line.decode(errors="replace").rstrip()


def panel_request(server, receiver, snapshot, beat_time, display_time):
    try:
        conn, _ = server.accept()
    except TimeoutError:
        return
    with conn:
        conn.settimeout(0.25)
        try:
            request = conn.recv(32)
            now = time.monotonic()
            ready = bool(snapshot.get("sync") and snapshot.get("data") and
                         now - beat_time < 12 and now - display_time < 4)
            data = dict(snapshot, available=True, ready=ready)
            if request != b"status":
                if not re.fullmatch(rb"(BC|Audio|Phone|Navi)[12]", request):
                    return
                data["queued"] = ready
                if ready:
                    receiver.stdin.write(request + b"\n")
                    receiver.stdin.flush()
            conn.sendall(json.dumps(data).encode())
        except OSError:
            return


def monitor(sender, receiver, tx, rx, radio=False, media=False):
    print("FPK display peer active, no J285 firmware", flush=True)
    snapshot = {"radio": radio, "media": media}
    beat_time = display_time = 0
    deadline = time.monotonic() + 40
    with tx.open("rb") as app, rx.open("rb") as link, socket.socket(socket.AF_UNIX) as server:
        if PANEL.is_socket():
            PANEL.unlink()
        server.bind(str(PANEL))
        server.listen(4)
        server.settimeout(0.06)
        try:
            while sender.poll() is None and receiver.poll() is None:
                for line in completed_lines(app):
                    if line.startswith(("FPK virtual UART ", "KombiSync ", "IVI ", "Native broker ",
                                        "ISO-TP socket ready", "USB WAV verified on read-only ")):
                        print(line, flush=True)
                for line in completed_lines(link):
                    heartbeat = LINK.fullmatch(line)
                    display = DISPLAY.fullmatch(line)
                    if heartbeat:
                        elapsed, beats, frames, changes = map(int, heartbeat.groups())
                        if beats <= snapshot.get("beats", 0):
                            raise SystemExit("Cluster heartbeat failed to advance")
                        snapshot.update(elapsed=elapsed, beats=beats, data=frames, changes=changes)
                        beat_time = time.monotonic()
                        deadline = beat_time + 15
                        if beats <= 5 or beats % 5 == 0:
                            print(line, flush=True)
                    elif display:
                        state, context, view, sync, focus, sent, answered, observed = display.groups()
                        snapshot.update(state=int(state), context=int(context), view=int(view), sync=sync == "true",
                                        focus=int(focus), sent=int(sent), answered=int(answered), observed=int(observed))
                        display_time = time.monotonic()
                    elif line.startswith(("panic:", "FPK receiver unavailable", "Kernel panic")):
                        raise SystemExit("Display peer failed")
                if time.monotonic() > deadline:
                    raise SystemExit("Cluster peer stopped reporting heartbeats")
                panel_request(server, receiver, snapshot, beat_time, display_time)
            raise SystemExit("Cluster guest stopped")
        finally:
            PANEL.unlink(missing_ok=True)


def paired(work, diagnose, model=False, live=False, radio=False, media=False):
    image = LOCAL / "backend/full.cpio"
    if not image.is_file():
        raise SystemExit("Missing full.cpio. Build the full MMI profile first.")
    devices = []
    if radio or media:
        from mmi_radio_menu import media_forwarding, prepare_menu
        image = prepare_menu(work, media=media)
        devices = ["-chardev", "ringbuf,id=rsc,size=65536", "-device", "pci-serial,chardev=rsc"]
    if media:
        devices.extend(["-device", "qemu-xhci,id=xhci",
                        "-drive", "if=none,id=stick,format=raw,readonly=on,file=media.img",
                        "-device", "usb-storage,bus=xhci.0,drive=stick"])
    # A private Unix socket joins only the two guests' second PL011 ports.
    option = "mmi_rstp=receiver" + (" mmi_observe=diagnose" if diagnose else "")
    if model:
        option += " mmi_link_model=1"
    if live:
        option += " mmi_observe=live"
    peer = guest("FPK-Receiver", 384, "vm.cpio", option, "-nic", "none",
                 "-chardev", "socket,id=fpk,path=fpk.sock,server=on,wait=off", "-serial", "chardev:fpk")
    rx, tx = work / "receiver.log", work / "mmi.log"
    with running(peer, work, rx, controls=live) as receiver:
        deadline = time.monotonic() + 15
        while b"FPK receiver ready" not in rx.read_bytes():
            if receiver.poll() is not None or time.monotonic() >= deadline:
                raise SystemExit("FPK receiver startup failed")
            time.sleep(0.1)
        name, profile = ("MMI-Diagnostics", "native") if diagnose else ("MMI-Paired", "full")
        network = "user,id=private,restrict=on"
        if live:
            network += f",hostfwd=unix:{LOCAL}/backend/rudi.sock-10.0.2.15:14713"
        if media:
            profile = "usb"
            network += media_forwarding(image, LOCAL / "backend/usb.sock")
        mmi = guest(name, 4096, image, f"mmi_epoch={int(time.time())} mmi_profile={profile} mmi_mode={name}",
                    "-netdev", network, "-device", "virtio-net-device,netdev=private",
                    "-chardev", "socket,id=fpk,path=fpk.sock", "-serial", "chardev:fpk", *devices)
        with running(mmi, work, tx) as sender:
            if live:
                monitor(sender, receiver, tx, rx, radio or media, media)
            target, other, timeout = (sender, receiver, 145) if diagnose else (receiver, sender, 40)
            deadline = time.monotonic() + timeout
            while target.poll() is None and other.poll() is None and time.monotonic() < deadline:
                time.sleep(0.2)
            if target.poll() != 0 or other.poll() is not None:
                raise SystemExit("Paired guest exited unexpectedly")
    role = "KombiSync display peer" if model else "RSTP transport receiver only"
    print(f"MMI {profile} profile + {role}, no J285")
    logs = [file.read_text(errors="replace") for file in (tx, rx)]
    for log in logs:
        previous = None
        for line in log.splitlines():
            if line == previous and line.startswith("FPK display "):
                continue
            previous = line
            if line.startswith(("KombiSync ", "FPK ", "IVI ", "Native broker ", "DSI ",
                                "Process mibkombisync2service ", "Process rstp_fpk ")):
                print(line)
        if any(marker in log for marker in ("Kernel panic", "Initramfs unpacking failed",
                                             "FPK receiver unavailable", "panic: ")):
            raise SystemExit("Guest or display peer failed")
    # Diagnostics report both the initial connection and the final DSI state.
    # A good first sample must not mask a disconnect during the observation.
    marker = "KombiSync local RSTP socket "
    if logs[0].count(marker) < (2 if diagnose else 1):
        raise SystemExit("Missing final MMI transport report")
    final = logs[0][logs[0].rindex(marker):]
    if (not final.startswith(marker + "connected\n")
            or "Native broker connected through local Unix sockets" not in logs[0]
            or not all(re.search(rf"^FPK virtual UART {key}:[1-9]\d*$", final, re.M) for key in ("tx", "rx"))
            or "FPK peer received INIT" not in logs[1]):
        raise SystemExit("Full MMI to FPK transport incomplete")
    if model:
        samples = [m for line in logs[1].splitlines() if (m := LINK.fullmatch(line))]
        displays = [m for line in logs[1].splitlines() if (m := DISPLAY.fullmatch(line))]
        if not samples or "FPK link model initialized" not in logs[1]:
            raise SystemExit("No cluster link model samples")
        if not displays or displays[-1].group(4) != "true":
            raise SystemExit("MMI has not synchronized the display and popup states")
        elapsed, beats, frames, _ = map(int, samples[-1].groups())
        if (beats < (25 if diagnose else 3) or frames == 0
                or (diagnose and elapsed < 110)
                or (not diagnose and "FPK link observation complete" not in logs[1])):
            raise SystemExit("Incomplete cluster heartbeat or missing application traffic")
    elif not re.search(r"^FPK application bytes received [1-9]\d*$", logs[1], re.M):
        raise SystemExit("No FPK application bytes")
    if diagnose:
        if ((not model and "FPK total bytes after 110s" not in logs[1]) or "Process rstp_fpk running" not in final
                or "Process mibkombisync2service running" not in final):
            raise SystemExit("Native transport diagnostic incomplete")
        if ("IVI KombiSync AS_RUNNING" not in final
                or "DSI DSIKombiSync,0 CONNECTED" not in final.splitlines()):
            raise SystemExit("Transport active but the native DSIKombiSync provider is not connected")
    elif "FPK receiver complete" not in logs[1]:
        raise SystemExit("FPK receiver stopped early")


def stop_pair(signum, frame):
    for stop_signal in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
        signal.signal(stop_signal, signal.SIG_IGN)
    raise SystemExit(128 + signum)


if __name__ == "__main__":
    if sys.argv[1:] == ["--append-runtime"]:
        append_runtime(sys.stdout.buffer)
        record(sys.stdout.buffer, "TRAILER!!!", 0)
        sys.exit(0)
    if sys.argv[1:] not in ([], ["--fpk"], ["--paired"], ["--paired", "--diagnose"],
                            ["--paired", "--model"], ["--paired", "--model", "--diagnose"],
                            ["--cluster-vm"], ["--cluster-vm", "--radio"], ["--cluster-vm", "--media"]):
        raise SystemExit("Usage: mmi-backend rstp [--fpk|--paired [--model] [--diagnose]]")
    for stop_signal in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
        signal.signal(stop_signal, stop_pair)
    fpk = bool(sys.argv[1:])
    with tempfile.TemporaryDirectory(prefix="rstp.", dir=LOCAL / "backend") as directory:
        receiver = sys.argv[1:2] in (["--paired"], ["--cluster-vm"])
        build(Path(directory), fpk, receiver)
        if receiver:
            live = sys.argv[1] == "--cluster-vm"
            paired(Path(directory), "--diagnose" in sys.argv[2:], live or "--model" in sys.argv[2:],
                   live, "--radio" in sys.argv[2:], "--media" in sys.argv[2:])
            sys.exit(0)
        command = guest("RSTP-Pair", 1800 if fpk else 1200, "vm.cpio",
                        "mmi_rstp=fpk" if fpk else "", "-nic", "none")
        # A fresh VM prevents stale connections crossing measurement windows.
        for silent in ([True, False] if fpk else [False]):
            args = command.copy()
            if silent:
                args[-1] += " mmi_control=silent"
            vm = subprocess.run(args, cwd=directory, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, timeout=35, check=True)
            verify(vm.stdout.decode(errors="replace").replace("\r", ""), fpk, silent)
