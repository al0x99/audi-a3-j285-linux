#!/usr/bin/env python3
"""Run the private ARM64 media guest across one or more measured cluster sessions."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import tempfile
from threading import Event
import time

import psutil

from bench import LINUX, LOCAL, PORTS, ROOT, probe, qmp_request, save, sha256
import mmi_j285_board as board
from resources import monitor


RUNTIMES = {"original": LOCAL / "qemu-arm", "rebuilt": LINUX / "bin/arm-9.2.4",
            "linux": LINUX / "bin/arm-9.2.4-r2"}
S02_MANIFEST = "d16321943c9bc3991d128c5dd9b9395f5c66b58a2d6cb25666ddac0611e1b319"


def check_parallel_goals(value, cpus, observe, runtime, radio, startup, pcm, media):
    if value is None:
        return
    d44 = runtime == "linux" and type(cpus) is int and cpus == 2 and observe and radio and startup
    if type(value) is not int or value != 16 or not d44 or pcm or media:
        raise ValueError("--parallel-goals 16 requires isolated D44 with --runtime linux --cpus 2 "
                         "--observe-mmi --trace-radio --trace-startup and no other observer")


def mmi_command(cpus, initrd, observe=False, runtime="original", *, trace_radio=False, trace_startup=False,
                trace_pcm=False, trace_media=False, parallel_goals=None, snapshot=None):
    check_parallel_goals(parallel_goals, cpus, observe, runtime, trace_radio, trace_startup, trace_pcm, trace_media)
    if trace_radio and not observe:
        raise ValueError("Radio tracing requires a temporary D5 overlay")
    if trace_startup and not trace_radio:
        raise ValueError("Startup tracing requires radio tracing")
    if trace_media and not trace_startup:
        raise ValueError("Media lifecycle tracing requires startup tracing")
    if trace_pcm and (not observe or trace_startup):
        raise ValueError("PCM tracing requires D5 without startup tracing")
    qemu = RUNTIMES[runtime]
    if runtime != "original":
        subprocess.run(["sha256sum", "--check", "--strict", "MANIFEST"], cwd=qemu, check=True)
    network = "user,id=private,restrict=on" + "".join(
        f",hostfwd=tcp:127.0.0.1:{host}-10.0.2.15:{guest}" for host, guest in PORTS.values())
    init = "/d5-boot" if observe else "/init"
    memory = []
    machine = "virt,accel=tcg"
    if snapshot:
        if cpus != 2 or runtime != "original" or observe:
            raise ValueError("S02 requires the original two-CPU runtime without observation overlays")
        # C21 saved a stopped guest before any cluster connection. Never share writable memory.
        memory = ["-object", "memory-backend-file,id=ram,size=5632M,"
                  f"mem-path={snapshot / 'ram'},share=off,readonly=on,rom=off"]
        machine += ",memory-backend=ram"
        payload = ["-incoming", "defer"]
    else:
        payload = ["-kernel", LOCAL / "linux-jammy", "-initrd", initrd, "-append",
                   f"console=ttyAMA0 rdinit={init} quiet panic=1 "
                   f"mmi_epoch={int(time.time())} mmi_profile=usb mmi_mode=MMI-Paired fbcon=nodefer"
                   + (" d5_trace=1" if trace_radio else "") + (" d5_startup=1" if trace_startup else "")
                   + (" d5_pcm=1" if trace_pcm else "") + (" d62_media=1" if trace_media else "")]
    return list(map(str, [
        qemu / "qemu-system-aarch64", "-L", qemu, "-name", "P3853-Linux-Media",
        *memory, "-machine", machine, "-cpu", "max", "-smp", cpus, "-m", "5632",
        "-nodefaults", "-serial", "stdio", "-monitor", "none", "-display", "none", "-no-reboot",
        "-qmp", "unix:mmi-qmp.sock,server=on,wait=off", "-netdev", network,
        "-device", "virtio-net-device,netdev=private",
        "-chardev", "socket,id=fpk,path=fpk.sock,server=on,wait=off,logfile=from-ivi,logappend=on",
        "-serial", "chardev:fpk", "-chardev", "ringbuf,id=rsc,size=65536",
        "-device", "pci-serial,chardev=rsc", "-device", "virtio-gpu-pci,xres=1540,yres=720",
        "-device", "qemu-xhci,id=xhci", "-drive",
        f"if=none,id=stick,format=raw,readonly=on,file={LOCAL / 'paired/media.img'}",
        "-device", "usb-storage,bus=xhci.0,drive=stick", *payload]))


def verify_snapshot(path, inputs):
    """Accept only the local, unpaired S02 checkpoint and its exact backing files."""
    data = (path / "snapshot.json").read_bytes()
    if hashlib.sha256(data).hexdigest() != S02_MANIFEST:
        raise ValueError("Expected the S02 P3853 manifest")
    meta = json.loads(data)
    devices = ("media.img", "linux-jammy", "qemu-system-aarch64")
    if (any(inputs[k] != meta["source_sha256"][k] for k in devices)
            or inputs["radio.cpio"] != meta["overlay"]["source_sha256"]):
        raise ValueError("The installed P3853 guest does not match S02")
    for name in ("state", "ram"):
        part = path / name
        if (part.is_symlink() or not part.is_file() or part.stat().st_size != meta["bytes"][name]
                or sha256(part) != meta["sha256"][name]):
            raise ValueError(f"S02 {name} mismatch")
    return meta


def restore_snapshot(sock, path):
    qmp_request(sock, {"execute": "migrate-set-capabilities",
                       "arguments": {"capabilities": [{"capability": "x-ignore-shared", "state": True}]}})
    qmp_request(sock, {"execute": "migrate-incoming", "arguments": {"uri": f"file:{path / 'state'}"}})
    deadline = time.monotonic() + 25
    while True:
        status = qmp_request(sock, {"execute": "query-migrate"})
        if status.get("status") == "completed":
            break
        if status.get("status") in ("failed", "cancelled") or time.monotonic() >= deadline:
            raise RuntimeError(f"S02 restore failed: {status}")
        time.sleep(.02)
    qmp_request(sock, {"execute": "cont"})


def now():
    return time.monotonic_ns() // 1000


def directory(name):
    if not re.fullmatch(r"A\d{3,5}", name):
        raise ValueError("Expected A and a 3..5 digit ARM boot identifier")
    return LINUX / "p" / name


def ports_available():
    for port, _ in PORTS.values():
        with socket.socket() as test:
            test.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            test.bind(("127.0.0.1", port))


def check_guest(root, pid, runtime="original"):
    proc = psutil.Process(pid)
    if Path(proc.cwd()) != root or Path(proc.exe()) != RUNTIMES[runtime] / "qemu-system-aarch64":
        raise RuntimeError("The recorded P3853 guest is no longer active")
    expected = {("127.0.0.1", port) for port, _ in PORTS.values()}
    listening = {tuple(c.laddr) for c in proc.net_connections(kind="tcp")
                 if c.status == psutil.CONN_LISTEN}
    if listening < expected:
        raise ConnectionRefusedError("P3853 forwards are not bound yet")
    if listening != expected:
        raise RuntimeError("Unexpected P3853 listener set")
    if not (root / "fpk.sock").is_socket():
        raise RuntimeError("Missing ARM UART")
    status = qmp_request(root / "mmi-qmp.sock", {"execute": "query-status"})
    if not status.get("running"):
        raise RuntimeError("The P3853 VM is not running")
    return proc.create_time()


def ready(sample):
    row = sample.get("checks", {}).get("/kombisync/mmidisplaystatuses", {})
    return ("/kombisync" in sample.get("registry", []) and row.get("status") == 200
            and type(row.get("items")) is int and row["items"] >= 0)


def missing_kombisync(sample):
    checks = sample.get("checks", {})
    return ("/kombisync" not in sample.get("registry", [])
            and checks.get("/kombisync/mmidisplaystatuses", {}).get("status") == 400
            and all(checks.get(path, {}).get("status") == 200
                    and type(checks[path].get("items")) is int and checks[path]["items"] > 0
                    for path in ("/media/players", "/entertainmentcontrol/sources")))


def sample_services():
    row = dict(start_us=now())
    try:
        row.update(probe(include_requests=False))
    except Exception as exc:
        row["error"] = type(exc).__name__
    row.update(host_us=now(), ready=ready(row))
    return row


class Attached:
    def __init__(self, path, state):
        self.path = path
        self.proc = psutil.Process(state["pid"])
        self.owner = psutil.Process(state["supervisor"])
        if not (self.owner.is_running() and self.proc.ppid() == self.owner.pid
                and check_guest(path, self.proc.pid, state.get("runtime", "original")) == state["birth"]):
            raise RuntimeError("Changed ARM boot identity")
        self.pid = self.proc.pid

    def poll(self):
        return None if self.proc.is_running() and self.owner.is_running() else 1


def attach(name, output, timeout, duration):
    path = directory(name)
    board.private_directory(path)
    deadline = now() + timeout * 1000000
    checks = []
    next_check = 0
    while True:
        state = json.loads((path / "status.json").read_bytes())
        if state["boot"] != name or state["phase"] == "closed":
            raise RuntimeError("ARM boot expired")
        if state.get("trace_media"):
            raise RuntimeError("Media startup diagnostics require an isolated ARM boot")
        if "parallel_goals" in state:
            raise RuntimeError("Parallel goal diagnostics require an isolated ARM boot")
        # Confirm readiness on fresh connections. Older supervisors also probed
        # the long-polling display request channel and may report a false timeout.
        if ("birth" in state and now() >= next_check and
                (state["ready"] or now() - state["started_us"] > 120000000)):
            if state["expires_us"] - now() < (duration + 45) * 1000000:
                raise RuntimeError("ARM lifetime is too short for the requested observation")
            guest = Attached(path, state)
            latest = sample_services()
            if latest["ready"]:
                checks.append(latest)
            else:
                checks.clear()
            next_check = now() + (1000000 if checks else 6000000)
            if len(checks) == 3 and guest.poll() is None:
                save(output / "arm.json", dict(boot=name, status=state, attached_us=now(),
                                               check=latest, confirmations=checks,
                                               provenance=sha256(path / "boot.json")))
                return guest
        if now() >= deadline:
            save(output / "arm-unavailable.json", state)
            raise TimeoutError("P3853 KombiSync unavailable")
        time.sleep(1)


@contextmanager
def ramdisk(root, source, observe, *, trace_startup=False, trace_pcm=False, trace_media=False, parallel_goals=None):
    if (trace_startup or trace_pcm or trace_media or parallel_goals is not None) and not observe:
        raise ValueError("Supplementary tracing requires a temporary D5 overlay")
    if not observe:
        yield source
        return
    import overlay
    if shutil.disk_usage("/dev/shm").free < (4 << 30):
        raise OSError("Insufficient RAM for the temporary observation overlay")
    with tempfile.TemporaryDirectory(prefix="a3-arm-", dir="/dev/shm") as temp:
        target = Path(temp) / "radio-d5.cpio"
        save(root / "overlay.json", overlay.build(source, target, trace_startup=trace_startup,
                                                  trace_pcm=trace_pcm, trace_media=trace_media,
                                                  parallel_goals=parallel_goals))
        yield target


PCM_LINE = re.compile(rb"D49P (?:B start=\d+ stop=\d+ period=100|"
                      rb"S i=([1-8]?\d) lo=\d+ hi=\d+ v=[0-5](?:,-?\d+){3}(?: \d+(?:,-?\d+){8}){0,4}|"
                      rb"E t=\d+ sent=\d+ missed=\d+ rc=[012])\r?\n")


def _pcm_arrivals(root, stop):
    """Bracket receipt of each complete serial line, not the underlying ALSA read.

    The supervisor can block on RUDI. Poll its existing log independently at
    100 ms. Keep only offsets, numeric indices (-1 begin, -2 end), and host
    CLOCK_MONOTONIC bounds. Missing/malformed records cannot confirm a slot.
    """
    with (root / "mmi.log").open("rb") as src, (root / "pcm-arrivals.jsonl").open("x", buffering=1) as dst:
        lower = None
        discard = False
        count = 0
        while count < 92:
            offset = src.tell()
            tick = now()
            line = src.readline(512)
            if not line.endswith(b"\n"):
                if len(line) == 512:
                    discard = True
                    continue
                src.seek(offset)
                lower = tick
                if stop.is_set():
                    return
                stop.wait(.1)
                continue
            upper = now()
            match = None if discard else PCM_LINE.fullmatch(line)
            discard = False
            if match:
                slot = int(match[1]) if match[1] else (-1 if line.startswith(b"D49P B") else -2)
                dst.write(json.dumps(dict(i=slot, offset=offset, bytes=len(line), previous_us=lower,
                                          host_us=upper), separators=(",", ":")) + "\n")
                count += 1
                if slot == -2:
                    return


@contextmanager
def pcm_clock(root, enabled):
    if not enabled:
        yield
        return
    with ThreadPoolExecutor(max_workers=1) as pool:
        stop = Event()
        worker = pool.submit(_pcm_arrivals, root, stop)
        try:
            yield
        finally:
            stop.set()
            worker.result()


def supervise(root, args, image):
    command = mmi_command(args.cpus, image, args.observe_mmi, args.runtime,
                          trace_radio=args.trace_radio, trace_startup=args.trace_startup,
                          trace_pcm=args.trace_pcm, trace_media=args.trace_media, parallel_goals=args.parallel_goals,
                          snapshot=args.snapshot)
    record = dict(boot=root.name, runtime=args.runtime, supervisor=os.getpid(), started_us=now(),
                  utc=datetime.now(timezone.utc).isoformat(), command=command,
                  git=subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
                  sha256={p.name:sha256(p) for p in (Path(command[0]), image,
                            LOCAL/"linux-jammy", LOCAL/"paired/media.img", Path(__file__))})
    if args.snapshot:
        record["snapshot"] = verify_snapshot(args.snapshot, record["sha256"])
        record["snapshot_verified_us"] = now()
    if args.trace_media:
        record["trace_media"] = True
    if args.parallel_goals is not None:
        import overlay
        if record["sha256"].get("radio-d5.cpio") != overlay.D65_SHA256:
            raise ValueError("Expected the verified D65 image before startup")
        record["parallel_goals"] = args.parallel_goals
    save(root / "boot.json", record)
    # QEMU 9.2 lacks exit-with-parent. setpriv execs it with the same PID.
    guard = ["setpriv", "--pdeathsig", "KILL"]
    with monitor(root, root), board.running(guard + command, root, root/"mmi.log", capture_stderr=True) as proc:
        state = dict(boot=root.name, runtime=args.runtime, supervisor=os.getpid(), pid=proc.pid, ready=False,
                     started_us=now(), phase="boot")
        if args.snapshot:
            state["snapshot"] = dict(path=str(args.snapshot), name=record["snapshot"]["name"],
                                     utc=record["snapshot"]["utc"], manifest_sha256=S02_MANIFEST)
        if args.trace_media:
            state["trace_media"] = True
        if args.parallel_goals is not None:
            state["parallel_goals"] = args.parallel_goals
        save(root / "status.json", state)
        try:
            state["qmp_timeouts"] = 0
            while True:
                if proc.poll() is not None or now()-state["started_us"] > 30000000:
                    raise RuntimeError("ARM UART or QMP startup failure")
                if (root / "fpk.sock").is_socket() and (root / "mmi-qmp.sock").is_socket():
                    if args.snapshot and "restored_us" not in state:
                        restore_snapshot(root / "mmi-qmp.sock", args.snapshot)
                        state["restored_us"] = now()
                    # The QMP greeting can precede the event loop during initrd loading.
                    try:
                        birth = check_guest(root, proc.pid, args.runtime)
                    except TimeoutError:
                        state["qmp_timeouts"] += 1
                        save(root / "status.json", state)
                    except ConnectionRefusedError:
                        pass  # QEMU creates its UNIX sockets before the TCP forwards.
                    else:
                        state.update(birth=birth, qmp_ready_us=now())
                        break
                time.sleep(.1)
            limit = state["started_us"] + 1000000 * args.lifetime
            state["expires_us"] = limit
            next_sample, successes = 0, 0
            with (root / "services.jsonl").open("x", buffering=1) as log, pcm_clock(root, args.trace_pcm):
                while now() < limit and proc.poll() is None:
                    if now() >= next_sample:
                        row = sample_services()
                        if "missing_kombisync_us" not in state and missing_kombisync(row):
                            state["missing_kombisync_us"] = row["host_us"]
                            print("Media is up, but KombiSync is absent and display status returned HTTP 400. "
                                  "Waiting for both display checks.", flush=True)
                        log.write(json.dumps(row, separators=(",", ":")) + "\n")
                        successes = successes + 1 if row["ready"] else 0
                        state.update(ready=successes >= 2, checked_us=row["host_us"],
                                     phase="available" if successes >= 2 else "waiting",
                                     services=len(row.get("registry", [])), checks=row.get("checks", {}))
                        if state["ready"]:
                            state.setdefault("first_ready_us", row["host_us"])
                        print(state["phase"], state["services"], row.get("error", ""), flush=True)
                        next_sample = row["host_us"] + (15000000 if state["ready"] else
                                                        500000 if args.snapshot else 6000000)
                    state["host_us"] = now()
                    save(root / "status.json", state)
                    if shutil.disk_usage(root).free < (2 << 30):
                        raise OSError("Insufficient space for ARM logs")
                    time.sleep(.5)
            if proc.poll() is not None:
                raise RuntimeError(f"P3853 exited early with code {proc.returncode}")
        finally:
            state.update(ready=False, phase="closed", host_us=now())
            save(root / "status.json", state)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("boot")
    parser.add_argument("--cpus", type=int, choices=[2, 4, 6, 8], default=2)
    parser.add_argument("--observe-mmi", action="store_true")
    parser.add_argument("--trace-radio", action="store_true",
                        help="Measure the DSI registration sequence in the private observation ramdisk")
    trace = parser.add_mutually_exclusive_group()
    trace.add_argument("--trace-startup", action="store_true",
                       help="Also sample Java startup goals and guest CPU pressure (requires --trace-radio)")
    trace.add_argument("--trace-pcm", action="store_true",
                       help="Observe playback counters for 90 s at D5 +660 s (use --observe-mmi --lifetime 1500)")
    parser.add_argument("--trace-media", action="store_true",
                        help="Trace media and filebrowser lifecycle on isolated ARM only (requires --trace-startup)")
    parser.add_argument("--parallel-goals", type=int, choices=[16],
                        help="Use 16 parallel startup goals only in the isolated two-CPU Linux D44 copy")
    parser.add_argument("--runtime", choices=RUNTIMES, default="original")
    parser.add_argument("--snapshot", type=Path, help="Restore the local C21 S02 checkpoint read-only")
    parser.add_argument("--lifetime", type=int, default=5400, help="Wall-clock upper bound in seconds")
    args = parser.parse_args()
    try:
        check_parallel_goals(args.parallel_goals, args.cpus, args.observe_mmi, args.runtime,
                             args.trace_radio, args.trace_startup, args.trace_pcm, args.trace_media)
    except ValueError as exc:
        parser.error(str(exc))
    if args.trace_radio and not args.observe_mmi:
        parser.error("--trace-radio requires --observe-mmi")
    if args.trace_startup and not args.trace_radio:
        parser.error("--trace-startup requires --observe-mmi and --trace-radio")
    if args.trace_media and not args.trace_startup:
        parser.error("--trace-media requires --observe-mmi, --trace-radio and --trace-startup")
    if args.trace_pcm and not args.observe_mmi:
        parser.error("--trace-pcm requires --observe-mmi")
    if not 60 <= args.lifetime <= 14400:
        parser.error("Choose an ARM lifetime between 60 and 14400 seconds")
    if args.snapshot:
        if args.runtime != "original" or args.cpus != 2 or args.observe_mmi:
            parser.error("--snapshot requires the original two-CPU runtime without observation overlays")
        args.snapshot = args.snapshot.resolve(strict=True)
        if "," in str(args.snapshot):
            parser.error("The checkpoint path must not contain commas")
    root = directory(args.boot)
    os.umask(0o077)
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, board.interrupted)
    with (LINUX / "experiment.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        ports_available()
        root.mkdir(parents=True, mode=0o700)
        with ramdisk(root, LOCAL / "paired/radio.cpio", args.observe_mmi, trace_startup=args.trace_startup,
                     trace_pcm=args.trace_pcm, trace_media=args.trace_media, parallel_goals=args.parallel_goals) as image:
            supervise(root, args, image)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
