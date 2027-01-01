#!/usr/bin/env python3
"""One cold attempt with K28 instrumentation, Linux P3853 and an isolated result directory."""
import argparse
import asyncio
from contextlib import contextmanager, redirect_stdout
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import lzma
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import traceback

import psutil

from bench import LAB_SIGNALS, LINUX, LIVE, LOCAL, ROOT, RUNS, needs_long_observer, save, sha256
from transport import endpoints
import mmi_j285_board as board
import mmi_j285_lab as k28
import boot
import arm
from resources import monitor
from rtx import adapter


@contextmanager
def publish(root, media_root=None, uart_delay_ms=0):
    ready = threading.Event()
    errors = []
    loop = asyncio.new_event_loop()
    stop = asyncio.Event()

    async def serve():
        try:
            async with endpoints(root, media_root, uart_delay_ms):
                ready.set()
                await stop.wait()
        except Exception as exc:
            errors.append(exc)
            ready.set()

    thread = threading.Thread(target=loop.run_until_complete, args=(serve(),), daemon=True)
    thread.start()
    try:
        if not ready.wait(8):
            raise TimeoutError("Cannot publish guest sockets")
        if errors:
            raise errors[0]
        yield
    finally:
        loop.call_soon_threadsafe(stop.set)
        thread.join(5)
        if not thread.is_alive():
            loop.close()
        else:
            raise RuntimeError("The MMI bridge did not release its clients")
        if errors:
            raise errors[0]


@contextmanager
def temporary_card(output):
    """Keep disposable eMMC staging off the system disk; retain all evidence in output."""
    shm = Path("/dev/shm")
    if not shm.is_dir() or shutil.disk_usage(shm).free < (2 << 30):
        save(output / "staging.json", dict(store="disk"))
        yield
        return
    original = board.card
    with tempfile.TemporaryDirectory(prefix="a3-card-", dir=shm) as temp:
        folder = Path(temp)

        def stage(root):
            original(folder)
            for name in ("assets.fat", "scratch.fat", "card.img"):
                (root / name).symlink_to(folder / name)
            save(output / "staging.json", dict(store="tmpfs", allocated=sum(
                f.stat().st_blocks * 512 for f in folder.iterdir())))

        board.card = stage
        try:
            yield folder
        finally:
            board.card = original


def snapshot_mmi(guest, root, output, start):
    """Keep K28's report local to the attempt, without following a growing boot log."""
    snapshot = root / "mmi.log"
    with (guest.path / "mmi.log").open("rb") as source:
        end = os.fstat(source.fileno()).st_size
        offset = max(0, end - (8 << 20))
        source.seek(offset)
        data = source.read(end - offset)
        if len(data) != end - offset or end < start:
            raise RuntimeError("The supervised MMI log was truncated during observation")
    with snapshot.open("xb") as dest:
        dest.write(data)
    save(output / "mmi-log.json", dict(boot=guest.path.name, start_at_attach=start,
                                      start=offset, end=end, sha256=sha256(snapshot)))


def paired(options, output):
    @contextmanager
    def partner(root, *, live, media, viewer):
        if not live or not media or viewer != LIVE:
            raise ValueError("Invalid media bench configuration")
        if options.attach:
            guest = arm.attach(options.attach, output, options.wait_ready, options.duration)
            start = (guest.path / "mmi.log").stat().st_size
            try:
                with publish(root, guest.path, options.uart_delay_ms):
                    yield guest
            finally:
                snapshot_mmi(guest, root, output, start)
            return
        command = arm.mmi_command(options.mmi_cpus, options.initrd, runtime=options.mmi_runtime or "original")
        save(output / "mmi-command.json", command)
        with board.running(command, root, root / "mmi.log", capture_stderr=True) as proc:
            end = time.monotonic() + 30
            while not (root / "fpk.sock").is_socket():
                if time.monotonic() > end or proc.poll() is not None:
                    raise RuntimeError("Cannot start the P3853 UART")
                time.sleep(.05)
            print("MMI UART created", proc.pid, flush=True)
            try:
                proc.wait(timeout=options.delay)
            except subprocess.TimeoutExpired:
                pass
            else:
                raise RuntimeError("P3853 exited during boot")
            with publish(root):
                yield proc
    return partner


def install_ack_window():
    """Apply the optional K28 scheduling experiment to this runner process only."""
    source = Path(k28.__file__).resolve()
    patch = Path(__file__).with_name("patches") / "nochain-ack.patch"
    changes = patch.read_bytes()
    inputs = dict(original=sha256(source), board=sha256(Path(board.__file__)),
                  patch=hashlib.sha256(changes).hexdigest())
    if inputs != {
        "original": "f36f47b87d500f67718a535e0a211e6848b14121eab37ac57a6c09b1a6698c31",
        "board": "93daee98a8f0137f4cc0fc69608efbd9cac2e4ed553f0eb61ca66fd1883d428b",
        "patch": "af04a6c8c0ddf29af27a596ca1a8b3494abea73a1fd032580bb86f754f789612",
    }:
        raise ValueError("Unexpected K28 or first-ACK patch revision")
    raw = subprocess.run(["patch", "--batch", "--silent", "--fuzz=0", "--output=-",
                          "--reject-file=-", "--no-backup-if-mismatch", str(source)],
                         input=changes, capture_output=True, check=True).stdout
    inputs["effective"] = hashlib.sha256(raw).hexdigest()
    if inputs["effective"] != "2aaa148567658b46daf4aa745665e6510c3eb3249d3a183bf7bc1ab214dedfa3":
        raise ValueError("Unexpected first-ACK module digest")
    # boot and capture share this module. Keep __file__ for K28's companion sources.
    exec(compile(raw, str(source), "exec"), vars(k28))
    return inputs


def instrument(options):
    build = board.board

    def command(root, *args, **kwargs):
        argv = build(root, *args, **kwargs)
        if options.accel == "kvm" or options.cpu != "default":
            cpu = argv.index("-cpu") + 1
            accel = argv.index("-accel") + 1
            if (argv[accel], argv[cpu]) != ("tcg,thread=multi", "max,vendor=GenuineIntel"):
                raise ValueError("Unexpected CPU model")
            # Apollo I2C and SPI attach directly to the userspace IOAPIC.
            if options.accel == "kvm":
                argv[accel] = "kvm,kernel-irqchip=" + options.irqchip
                if "-msr-" in options.profile:
                    # TCG reads an unimplemented MSR as zero. KVM injects #GP
                    # instead, which INTEGRITY handles as a fatal interrupt.
                    argv[accel] += ",x-lab-msr=on"
            model = options.cpu if options.cpu != "default" else "host"
            argv[cpu] = model + ",vendor=GenuineIntel,pmu=off"
            for n in (2, 4, 6):
                entry = argv.index(f"max-x86_64-cpu,apic-id={n}")
                argv[entry] = f"{model}-x86_64-cpu,apic-id={n}"
        if "-clock-" in options.profile:
            index = argv.index("-accel") + 1
            if "-rtc" in argv or (options.accel == "tcg" and argv[index] != "tcg,thread=multi"):
                raise ValueError("Unexpected clock or accelerator")
            if options.accel == "tcg":
                argv[index] += f",x-lab-divisor={options.clock_divisor}"
            argv.extend(["-rtc", "clock=vm"])
        if options.loader_monitor:
            argv.extend(["-qmp", "unix:loader.sock,server=on,wait=off"])
            with (root / "events").open("a") as out:
                out.write("hpet_ram_write\nsdhci_response4\n")
        if options.observer == "lifecycle":
            index = argv.index("./exec.so")
            if argv[index-1] != "-plugin":
                raise ValueError("Unexpected exec probe syntax")
            del argv[index-1:index+1]
            # K28's report reads this file even when no executable was sampled.
            (root / "matches").write_text("# exec.so disabled by Linux operator\n")
        return argv
    return command


def device_setup(options, request_root=None):
    configure = k28.gpu_options

    def apply(command, cfg):
        configure(command, cfg)
        # A killed runner must not leave its guest behind.
        command += ["-run-with", "exit-with-parent=on"]
        if options.live_bus:
            import bus
            k28.device_options(command, "apollo-500", f"x-lab-bus={request_root / bus.LINK}")
            if options.input:
                k28.device_options(command, "apollo-spi1", f"x-lab-bus={request_root / bus.LINK}")
                if options.instrument_cadence_ms != 100:
                    k28.device_options(command, "apollo-spi1",
                                       f"x-instrument-cadence-ms={options.instrument_cadence_ms}")
        elif request_root is not None:
            k28.device_options(command, "apollo-500", f"x-frame-dir={request_root}")
        if options.csi_ring:
            k28.device_options(command, "apollo-ipu4", f"x-csi-ring={request_root.parent / 'csi-ring'}")
        if "-refresh-" in options.profile:
            k28.device_options(command, "apollo-spi1",
                f"x-instrument-period-ms={options.instrument_ms},x-settings-period-ms={options.settings_ms}")
        if options.memo != "off":
            k28.device_options(command, "apollo-500", "x-memo-mode=" +
                               ("1" if options.memo == "verify" else "2"))
        if options.scan_compare:
            k28.device_options(command, "apollo-500", "x-scan-compare=on")
        if options.scan_cost:
            k28.device_options(command, "apollo-500", "x-scan-cost=on")
        if options.scan_count:
            mode = {"off": 0, "verify": 1, "use": 2}[options.scan_count]
            k28.device_options(command, "apollo-500", f"x-scan-count={mode}")
        if options.serial8:
            k28.device_options(command, "apollo-500", "x-serial8=on")
        if options.rcs_thread:
            k28.device_options(command, "apollo-500", "x-rcs-thread=on")
        adapter.configure_raster(options, command, k28)
        if options.lab_signal:
            k28.device_options(command, "apollo-spi1", f"x-lab-signal={LAB_SIGNALS[options.lab_signal]}")
        if getattr(options, "records", False):
            k28.device_options(command, "apollo-spi1", "x-record-input=on")
        if options.small_draws:
            k28.device_options(command, "apollo-500", "x-small-draws=on")
        if options.pixel8 != "off":
            k28.device_options(command, "apollo-500", "x-pixel8=" + ("1" if options.pixel8 == "verify" else "2"))
        if options.dac_mode != "flat":
            k28.device_options(command, "apollo-i2c2", "x-dac-paged=on,x-dac-hot=" +
                               ("on" if options.dac_mode == "hot" else "off"))
        if "-speaker-" in options.profile:
            k28.device_options(command, "apollo-i2c2", f"x-speaker-ohms={options.speaker_ohms}")
        if options.observer == "none":
            positions = [i for i, x in enumerate(command) if x in ("-plugin", "--plugin")]
            if ([command[i+1] for i in positions] != ["./exec.so", "./lifecycle.so"]
                    or cfg.capture or cfg.flow or cfg.app_trace):
                raise ValueError("Unexpected plugin configuration")
            for i in reversed(positions):
                del command[i:i+2]
    return apply


@contextmanager
def chaining_times(output):
    """Measure the two QMP round trips separately from the SAM display wait."""
    original = board.set_chaining
    requests = []

    def measured(root, enabled):
        row = dict(mode="log none" if enabled else "log nochain", ok=False, start_us=k28.mono_us())
        try:
            original(root, enabled)
            row["ok"] = True
        finally:
            row["return_us"] = k28.mono_us()
            requests.append(row)

    board.set_chaining = measured
    try:
        yield
    finally:
        board.set_chaining = original
        if requests:
            save(output / "qmp-chaining.json", requests)


@contextmanager
def observer_source(options, output):
    """Keep long-run coverage of the original seven checks without touching guest state."""
    if not options.trace_alive:
        yield
        return
    original = k28.__file__
    module = Path(original).resolve()
    plugin = module.with_name("mmi_j285_lifecycle.c")
    if sha256(plugin) != "8504f75ea2806ae465b817393be8de7bc9788447f7b7b7ee1fcf596dd1276a9a":
        raise ValueError("Unexpected K28 observer source")
    raw = plugin.read_bytes()
    anchor = b"    if (n <= 65536 && (s->va == 0x11b3a08"
    if raw.count(anchor) != 1:
        raise ValueError("Unexpected K28 observer sampling rule")
    # K28 compiles and hashes its C observer next to its own module. Stage both
    # files privately so the unmodified reader records the effective hashes.
    stage = output / "observer"
    stage.mkdir(mode=0o700)
    shutil.copyfile(module, stage / module.name)
    add = (b"    /* Host-only slot observations. Keep the standard prefix elsewhere. */\n"
           b"    if (n <= 65536 && (s->va == 0x1ca59e4 || s->va == 0x1e1dcdf ||\n"
           b"                       s->va == 0x1e1d802 || s->va == 0x1e1dd58))\n"
           b"        return n;\n")
    # APP and IPU share the dense sampling rule. The seven checks keep their own limit.
    extended = needs_long_observer(options.duration, options.app_trace)
    rule = anchor.replace(b"65536", b"327680") if extended else anchor
    (stage / plugin.name).write_bytes(raw.replace(anchor, add + rule))
    k28.__file__ = str(stage / module.name)
    try:
        yield
    finally:
        k28.__file__ = original


def experiment(cfg, options, output, root):
    with (temporary_card(output) as folder, monitor(output, root), chaining_times(output),
          observer_source(options, output)):
        requests = None
        if options.scan_store == "tmpfs":
            if folder is None:
                raise OSError("Insufficient space for private A1 requests in /dev/shm")
            requests = folder / "scan"
            requests.mkdir(mode=0o700)
        if options.csi_ring:
            from phone import ring
            ring.create(folder / "csi-ring")
            (root / "csi-ring").symlink_to(folder / "csi-ring")
        if options.live_bus:
            import bus
            import capture
            path = requests / bus.LINK
            bus.create(path, slots=16)
            k28.LivePlane = capture.bus_recorder(False, path, a1_compression=options.a1_compression)
            if options.input:
                k28.VehicleInput = bus.vehicle_input(path)
        elif options.capture_ms:
            import capture
            k28.LivePlane = capture.recorder(not options.standalone, options.capture_ms,
                                            confirm_plane=options.confirm_plane, scan_poll_ms=options.scan_poll_ms,
                                            scan_preallocate=options.scan_preallocate,
                                            a1_compression=options.a1_compression, request_root=requests)
            if not options.standalone:
                k28.ClusterInput = capture.cluster_recorder()
                if options.input and options.scan_store == "tmpfs":
                    k28.VehicleInput = capture.vehicle_recorder()
        k28.gpu_options = device_setup(options, requests)
        try:
            k28.experiment(argparse.Namespace(**cfg), output, root)
        except RuntimeError as error:
            if options.observer != "none" or str(error) != "No complete lifecycle summary":
                raise
            command = json.loads((output / "run.json").read_bytes())["command"]
            marks = json.loads((output / "host.json").read_bytes())
            if ("-plugin" in command or (output / "lifecycle.trace").exists() or
                    not any(e == "observation.end" for _, e in marks)):
                raise
            save(output / "unobserved.json", dict(reason=str(error), plugins=[],
                k28="NOT TESTED", lifecycle="NOT TESTED", render="NOT TESTED"))
            print("No TCG plugins. K28 verification NOT TESTED. Analyze DMA independently.")
            # K28 stops before its own freshness check, so a black display must fail here.
            with (output / "qemu.log").open("rb") as log:
                if not any(re.match(rb"APL present .*different=[1-9]", line) for line in log):
                    raise RuntimeError("No visible A1 frame") from error


def preserve_partial_traces(root: Path, output: Path, report):
    """Keep diagnostics if recorder shutdown failed before K28 copied its logs."""
    import retention

    for name in ("console", "qemu.log", "lifecycle.trace", "scan.state"):
        try:
            if (output / name).exists() or not (root / name).is_file():
                continue
            # Never fill a missing closed-run input with an interrupted trace.
            with (retention.publish(output / (name + ".partial")) as pending,
                  retention.reader(root / name) as src, retention.private_file(pending) as dst):
                shutil.copyfileobj(src, dst, length=retention.CHUNK)
            print(f"Saved interrupted trace: {name}.partial", file=report)
        except (OSError, ValueError) as error:
            print(f"Could not preserve interrupted trace {name}: {error}", file=report)


def release_stale(manifest):
    """Free a session whose runner was killed. Its evidence stays in the run directory."""
    owner = json.loads(manifest.read_bytes())
    if psutil.pid_exists(owner["pid"]) or any(
            p.info["cwd"] == owner["root"] for p in psutil.process_iter(["cwd"])):
        raise RuntimeError("Unreleased cluster session")
    card = Path(owner["root"]) / "card.img"
    if card.is_symlink():
        folder = card.readlink().parent
        if folder.parent == Path("/dev/shm") and folder.name.startswith("a3-card-"):
            shutil.rmtree(folder, ignore_errors=True)
    manifest.unlink()
    print(f"Released the session of killed run {owner['run']}")


class BenchLink(board.Link):
    record_edges = False

    def __init__(self, root, **kwargs):
        super().__init__(root, **kwargs)
        self.destination = root / "fpk.json"
        self.history = root.parent / "fpk-samples.jsonl"
        self.edges = root.parent / "fpk-edges.jsonl"
        self.previous = None
        self.due = 0

    def sample(self):
        ready = super().sample()
        now = time.monotonic()
        if not self.record_edges and now < self.due:
            return ready
        entry = dict(ready=ready,
            J285=dict(self.j285.summary(), ack=self.j285.ack),
            P3853=dict(self.mmi.summary(), ack=self.mmi.ack))
        sample = dict(host_us=k28.mono_us(), **entry)
        if self.record_edges:
            # Date each existing runner tick. Keep the 250 ms public cadence
            # and the change-only history used for legacy results.
            with self.edges.open("a") as out:
                out.write(json.dumps(sample, separators=(",", ":")) + "\n")
        if now >= self.due:
            save(self.destination, sample)
            if entry != self.previous:
                with self.history.open("a") as out:
                    out.write(json.dumps(sample, separators=(",", ":")) + "\n")
                self.previous = entry
            self.due = now + .25
        return ready


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("name")
    parser.add_argument("--duration", type=int, default=240)
    parser.add_argument("--profile", choices=["reference", "vector", "transferred", "vector-dac",
                                              "k29", "k29-dac", "k29-memo-dac",
                                              "k29-kvm-memo-dac", "k29-kvm-memo-refresh-dac",
                                              "k29-kvm-memo-refresh-clock-dac",
                                              "k29-kvm-memo-refresh-clock-ipu-dac",
                                              "k29-kvm-memo-refresh-clock-ipu-opt-dac",
                                              "k29-kvm-memo-refresh-clock-ipu-simd-dac",
                                              "k29-kvm-memo-refresh-clock-ipu-simd-scan-dac",
                                              "k29-kvm-memo-refresh-clock-ipu-simd-scan-records-dac",
                                              "k29-kvm-memo-refresh-clock-ipu-simd-scan-cost-dac",
                                              "k29-kvm-memo-refresh-clock-ipu-simd-scan-cost-mmio-dac",
                                              "k29-kvm-memo-refresh-clock-ipu-simd-scan-cost-count-dac",
                                              "k29-kvm-memo-refresh-clock-ipu-simd-scan-serial-dac",
                                              "k29-kvm-memo-refresh-clock-ipu-simd-scan-serial-msr-dac",
                                              "k29-kvm-memo-refresh-clock-ipu-simd-scan-serial-msr-dev-dac",
                                              "k29-kvm-memo-refresh-clock-ipu-simd-scan-signals-dac",
                                              "k29-kvm-memo-refresh-speaker-dac",
                                              "k29-kvm-memo-refresh-speaker-y0-dac"], default="reference")
    parser.add_argument("--speaker-ohms", type=int, choices=[0, 8], default=0,
                        help="Virtual load for MICDET, zero denotes an open circuit")
    parser.add_argument("--instrument-ms", type=int, default=0,
                        help="Refresh repeated synthetic inputs, always send changed commands")
    parser.add_argument("--instrument-cadence-ms", type=int, choices=(20, 40, 100), default=100,
                        help="Minimum virtual delay between SPI gauge updates on the standalone lab bus")
    parser.add_argument("--settings-ms", type=int, default=1000)
    parser.add_argument("--accel", choices=["tcg", "kvm"], default="tcg")
    parser.add_argument("--clock-divisor", type=int, choices=[1, 2, 4], default=1,
                        help="Diagnostic virtual clock rate for the x86 MTTCG clock profile")
    parser.add_argument("--irqchip", choices=["split", "off"], default="split")
    parser.add_argument("--cpu", choices=["default", "SandyBridge-v1", "Denverton-v2"], default="default")
    parser.add_argument("--resume-us", type=int, default=750)
    parser.add_argument("--memo", choices=["off", "verify", "use"], default="off")
    parser.add_argument("--pixel8", choices=["off", "verify", "use"], default="off",
                        help="Vectorize staged pixel spans with optional scalar replay before DMA")
    parser.add_argument("--scan-compare", action="store_true", help="Compare repeated A1 scans after full DMA")
    parser.add_argument("--scan-cost", action="store_true", help="Time the A1 timer, scan and DMA callbacks")
    parser.add_argument("--scan-mmio", action="store_true", help="Trace TCG pipe A accesses across the BQL")
    parser.add_argument("--scan-count", choices=["off", "verify", "use"],
                        help="Use the AVX2 scan counter or compare it against the scalar counters")
    parser.add_argument("--serial8", action="store_true", help="Use pixel8 on eligible serial draws")
    parser.add_argument("--rcs-thread", action="store_true",
                        help="Execute render contexts on their own thread, the slice options then have no effect")
    parser.add_argument("--lab-signal", choices=LAB_SIGNALS, help="Observe one synthetic KSS field")
    parser.add_argument("--records", action="store_true", default=argparse.SUPPRESS,
                        help="Read simulated road levels from the private records.bin table")
    parser.add_argument("--trace-alive", action="store_true",
                        help="Retain individual watchdog slot observations during a long run")
    parser.add_argument("--small-draws", action="store_true", help="Enable parallel draws down to 32768 pixels")
    parser.add_argument("--dac-mode", choices=["flat", "paged", "hot"], default="flat")
    parser.add_argument("--workers", type=int, choices=range(1, 9), default=4)
    parser.add_argument("--input", action="store_true")
    parser.add_argument("--italian", action="store_true")
    parser.add_argument("--clock", action="store_true")
    parser.add_argument("--csi", choices=["black", "bands", "video"], default="video")
    parser.add_argument("--delay", type=float, default=3)
    parser.add_argument("--mmi-cpus", type=int, choices=[2, 4, 6, 8], default=2)
    parser.add_argument("--mmi-runtime", choices=arm.RUNTIMES, help="QEMU build for an integrated cold boot")
    parser.add_argument("--initrd", type=Path, default=LOCAL / "paired/radio.cpio")
    parser.add_argument("--timing", choices=["window", "chain", "nochain"], default="window")
    parser.add_argument("--nochain-ack", action="store_true",
                        help="Start the MTTCG window on first KSS ACK, falling back to observed STAGE2")
    parser.add_argument("--observer", choices=["full", "lifecycle", "none"], default="full")
    parser.add_argument("--boot-trace", action="store_true")
    parser.add_argument("--app-trace", action="store_true", help="Record K28 application queues and handlers")
    parser.add_argument("--fpk-edges", action="store_true", help="Record FPK status at every runner tick")
    parser.add_argument("--manager-trace", action="store_true", help="Trace the GSS to HMI startup handshake")
    parser.add_argument("--raw-timeline", action="store_true", help="Keep the uncompressed K28 event timeline")
    parser.add_argument("--capture-ms", type=int, default=0,
                        help="Enable lossless A1 recording beyond 32 images at this sampling interval")
    parser.add_argument("--a1-compression", type=int, choices=[1, 6],
                        help="Lossless zlib level for new live A1 rasters with --capture-ms. "
                             "Use 1 for speed (default) or 6 for smaller files. At 6, a full queue aborts "
                             "the capture. CSI and scan files stay at 1.")
    parser.add_argument("--confirm-plane", action="store_true",
                        help="Confirm A1 state after each snapshot and before publication")
    parser.add_argument("--scan-poll-ms", type=int, choices=[1, 2, 5, 20], default=20,
                        help="Status check interval within each A1 request")
    parser.add_argument("--scan-store", choices=["disk", "tmpfs"], default="disk",
                        help="Directory for the one-shot frame.req. Recordings always remain on disk.")
    parser.add_argument("--scan-preallocate", action="store_true",
                        help="Reserve space for one A1 frame before the emulator sees the request")
    parser.add_argument("--loader-monitor", action="store_true")
    parser.add_argument("--loader-affinity", choices=["default", "spread", "shared"], default="default")
    parser.add_argument("--hpet", action="store_true")
    parser.add_argument("--standalone", action="store_true", help="Run the x86 and SAM pair without P3853")
    parser.add_argument("--mmi-equipment", choices=("audio", "all"),
                        help="L4C equipment on the simulated vehicle input of a paired P3853 run")
    peer = parser.add_mutually_exclusive_group()
    peer.add_argument("--phone", metavar="SCENARIO",
                      help="Standalone simulated phone on 127.0.0.1:3858, e.g. '1:content=map,2:drive=on'")
    parser.add_argument("--phone-road", action="store_true",
                        help="Use the local road page as the only instrument controller with --phone")
    parser.add_argument("--road-publish-ms", type=int, choices=(25, 80), default=80,
                        help="Minimum delay between gauge requests from the local road page")
    parser.add_argument("--phone-movie", type=Path,
                        help="Offer one local movie to the simulated phone while road and SPI confirm standstill")
    peer.add_argument("--video", metavar="ARGUMENTS", type=shlex.split,
                      help="Standalone player on 127.0.0.1:3862, e.g. 'film.mp4 --marker --script 0:play'. "
                           "Use --input to confirm standstill and --live-bus for latch measurements")
    parser.add_argument("--live-bus", action="store_true",
                        help="Standalone shared-memory A1 recording and vehicle commands on a compatible build")
    parser.add_argument("--csi-ring", action="store_true",
                        help="Exchange standalone phone or video CSI frames via a private shared-memory ring")
    parser.add_argument("--attach", help="Reuse a supervised P3853 boot, e.g. A001")
    parser.add_argument("--uart-delay-ms", type=int, default=0,
                        help="Delay the ARM UART connection while buffering J285 TX")
    parser.add_argument("--wait-ready", type=int, default=480)
    parser.add_argument("--seconds", type=int, default=5)
    parser.add_argument("--hypothesis", required=True)
    parser.add_argument("--control", required=True)
    parser.add_argument("--variable", required=True)
    adapter.add_arguments(parser)
    args = parser.parse_args()
    adapter.validate(parser, args)
    if not re.fullmatch(r"L\d{3,5}", args.name) or not 5 <= args.duration <= 14400 or not 0 <= args.delay <= 600:
        parser.error("Provide a new L-number and valid durations")
    if args.observer == "none" and (args.boot_trace or args.app_trace or args.manager_trace):
        parser.error("Boot and application probes require lifecycle observation")
    if args.boot_trace and args.manager_trace:
        parser.error("Use a separate run to keep the loader probe indices fixed")
    if args.capture_ms and not 50 <= args.capture_ms <= 500 and not (
            args.confirm_plane and args.scan_store == "tmpfs" and args.capture_ms in (16, 33)):
        parser.error("Use 50..500 ms or 16/33 ms for a confirmed tmpfs scan")
    if args.a1_compression is None:
        args.a1_compression = 1
    elif not args.capture_ms:
        parser.error("--a1-compression requires --capture-ms")
    if args.confirm_plane and not args.capture_ms:
        parser.error("--confirm-plane requires --capture-ms")
    simulated = args.phone is not None or args.video is not None
    if args.mmi_equipment and args.standalone:
        parser.error("--mmi-equipment requires a paired P3853 run")
    if args.phone_road and (args.phone is None or not args.input or not args.standalone):
        parser.error("--phone-road requires --standalone --phone and --input")
    if args.road_publish_ms != 80 and not args.phone_road:
        parser.error("--road-publish-ms requires --phone-road")
    if args.instrument_cadence_ms != 100 and not (args.live_bus and args.input and args.instrument_ms):
        parser.error("--instrument-cadence-ms requires --live-bus, --input and --instrument-ms")
    if args.phone_movie and (not args.phone_road or not args.live_bus or not args.phone_movie.is_file()):
        parser.error("--phone-movie requires an existing file, --phone-road and --live-bus")
    if (simulated or args.live_bus or args.csi_ring) and not args.standalone:
        parser.error("--phone, --video, --live-bus and --csi-ring require --standalone")
    if args.video is not None and (not args.video or any(flag.split("=", 1)[0] in
            ("--root", "--output", "--live", "--offline") for flag in args.video)):
        parser.error("--video requires a film and uses the runner's root, live and output directories")
    if args.csi_ring and not (simulated and args.scan_store == "tmpfs"):
        parser.error("--csi-ring requires --phone or --video and --scan-store tmpfs")
    if args.live_bus:
        if not (args.capture_ms and args.confirm_plane and args.scan_store == "tmpfs"):
            parser.error("--live-bus requires --capture-ms, --confirm-plane and --scan-store tmpfs")
        if args.input and not args.instrument_ms:
            parser.error("--live-bus with --input requires --instrument-ms")
        args.scan_poll_ms = 20  # The device publishes latches without file requests.
    if args.scan_poll_ms != 20 and not args.confirm_plane:
        parser.error("Faster --scan-poll-ms requires --confirm-plane")
    if args.scan_preallocate and (args.scan_store != "tmpfs" or args.scan_poll_ms == 20):
        parser.error("--scan-preallocate requires --scan-store tmpfs and --scan-poll-ms 1, 2 or 5")
    if args.scan_store == "tmpfs" and (not args.confirm_plane or "-simd-scan-" not in args.profile):
        parser.error("A1 tmpfs requests require --confirm-plane and the simd-scan build")
    if args.scan_cost and (not args.confirm_plane or "-scan-cost-" not in args.profile):
        parser.error("--scan-cost requires the scan-cost build and --confirm-plane")
    if args.scan_mmio != ("-cost-mmio-" in args.profile) or (args.scan_mmio and not args.scan_cost):
        parser.error("--scan-mmio and the cost-mmio build require one another and --scan-cost")
    if bool(args.scan_count) != ("-cost-count-" in args.profile) or (args.scan_count and not args.scan_cost):
        parser.error("--scan-count and the cost-count build require one another and --scan-cost")
    if args.serial8 and ("-scan-serial-" not in args.profile or args.pixel8 == "off"):
        parser.error("--serial8 requires the scan-serial build and --pixel8 verify or use")
    if args.trace_alive and (args.observer == "none" or args.lab_signal):
        parser.error("--trace-alive requires lifecycle observation without signal probes")
    if getattr(args, "records", False) and (
            "-scan-records-" not in args.profile or not args.input or args.live_bus or args.csi_ring or args.rcs_thread):
        parser.error("--records requires scan-records, --input and the file transport without --rcs-thread")
    if args.lab_signal and ("-scan-signals-" not in args.profile or not args.input
                            or args.instrument_ms < 1000 or not args.app_trace or args.observer != "full"
                            or args.boot_trace or args.manager_trace or args.accel != "tcg"):
        parser.error("--lab-signal requires scan-signals, --input, refresh >= 1000 ms, "
                     "full TCG APP tracing and no manager or boot probes")
    if args.attach and (args.standalone or not 1 <= args.wait_ready <= 900):
        parser.error("Attaching requires a paired run and a bounded readiness timeout")
    if args.mmi_runtime and (args.standalone or args.attach):
        parser.error("--mmi-runtime requires an integrated cold boot")
    if args.uart_delay_ms and (not args.attach or not 1 <= args.uart_delay_ms <= 90000):
        parser.error("The UART delay requires --attach and at most 90000 ms")
    if args.loader_monitor and (args.observer != "none" or args.timing != "chain"):
        parser.error("Use --loader-monitor with --observer none --timing chain")
    if args.irqchip != "split" and args.accel != "kvm":
        parser.error("Only KVM has a configurable kernel IRQ chip")
    if args.clock_divisor != 1 and "-clock-" not in args.profile:
        parser.error("Virtual clock scaling needs the clock profile")
    if "-clock-" in args.profile and args.accel != "tcg" and (
            "-msr-" not in args.profile or args.clock_divisor != 1):
        parser.error("The experimental clock requires MTTCG. KVM runs the -msr- build at divisor 1")
    if args.loader_affinity != "default" and (not args.boot_trace or args.timing != "window"):
        parser.error("The loader affinity test needs --boot-trace and --timing window")
    if args.nochain_ack and (args.timing != "window" or args.loader_affinity != "default"):
        parser.error("--nochain-ack requires window timing and standard loader affinity")
    if args.accel == "kvm":
        if args.observer != "none" or args.timing != "chain" or "-kvm-" not in args.profile:
            parser.error("KVM requires a KVM profile, --observer none and --timing chain")
        if not os.access("/dev/kvm", os.R_OK | os.W_OK) or os.geteuid() == 0:
            parser.error("Use an unprivileged user with access to /dev/kvm")
    if not 1 <= args.resume_us <= 100000:
        parser.error("RCS resume interval out of range")
    if args.dac_mode != "flat" and not args.profile.endswith("-dac"):
        parser.error("Choose a profile built with the DAC patch")
    if args.speaker_ohms and (args.dac_mode == "flat" or "-speaker-" not in args.profile):
        parser.error("The virtual speaker load requires a speaker build and a paged DAC")
    if args.memo != "off" and "-memo-" not in args.profile:
        parser.error("Choose a profile built with the identity draw cache")
    if args.pixel8 != "off" and "-ipu-simd-" not in args.profile:
        parser.error("Choose the clock-ipu-simd profile for --pixel8")
    if (args.scan_compare or args.small_draws) and "-ipu-opt-" not in args.profile:
        parser.error("Choose the clock-ipu-opt profile for experimental scan and draw options")
    if (args.instrument_ms or args.settings_ms != 1000) and "-refresh-" not in args.profile:
        parser.error("Signal periods require a refresh build")
    if args.instrument_ms and (not args.input or not 100 <= args.instrument_ms <= 30000):
        parser.error("Repeated instrument signals need --input and a period of 100..30000 ms")
    if not 1000 <= args.settings_ms <= 30000:
        parser.error("Choose a 1000..30000 ms settings period")
    if args.workers < 2:
        parser.error("The Gen9 pool requires two to eight workers")
    if not args.initrd.resolve().is_relative_to(LOCAL):
        parser.error("Use a local laboratory ramdisk")
    if shutil.disk_usage(LINUX).free < (3 << 30):
        raise OSError("Insufficient disk space for recording")
    os.umask(0o077)
    cfg = json.loads(Path(__file__).with_name("p100.json").read_bytes())
    if args.trace_alive and cfg.get("capture"):
        parser.error("--trace-alive excludes the separate GLES capture plugin")
    if args.nochain_ack:
        if cfg.get("spi") != "run":
            parser.error("--nochain-ack requires the KSS run profile")
        cfg["nochain_ack"] = True
        cfg.update({f"nochain_{key}_sha256": value for key, value in install_ack_window().items()})
    board.EMU = (LOCAL / "j285/qemu-apl-eu" if args.profile == "transferred"
                 else LINUX / "bin" / args.profile)
    board.QEMU = board.EMU / "qemu-system-x86_64"
    k28.ROOT = LINUX
    BenchLink.record_edges = args.fpk_edges
    board.Link = BenchLink
    adapter.configure_affinity(args, board)
    board.board = instrument(args)
    boot.configure(args)
    if args.lab_signal:
        import signal_probes
        if not cfg.get("display_trace") or cfg.get("capture") or cfg.get("flow") or cfg.get("spi") != "run":
            parser.error("--lab-signal requires the P100 display and SPI configuration")
        signal_probes.install(LAB_SIGNALS[args.lab_signal])
    cfg.update(name=args.name, qemu=board.QEMU, duration=args.duration, require_render=args.seconds,
               observer=args.observer, rcs_resume_us=args.resume_us, app_trace=args.app_trace,
               raster_workers=args.workers, timing=args.timing, vehicle_input=args.input, mfl=args.input,
               italian=args.italian, clock_rome=args.clock, csi_input="black" if args.csi == "black" else "live",
               csi_video=args.csi == "video", require_capture=args.csi != "black",
               require_composite=args.csi == "video")
    if args.standalone:
        cfg.update(paired=False, media=False, csi_input="black", csi_video=False,
                   require_capture=False, require_composite=False)
    if args.mmi_equipment:
        cfg["mmi_equipment"] = args.mmi_equipment
    if simulated:
        # K28 needs its UART peer and live CSI input. The original P3853 is absent.
        cfg.update(paired=True, csi_input="live", csi_video=True, mmi_equipment="all")
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, board.interrupted)
    lock_path = arm.directory(args.attach) / "attempt.lock" if args.attach else LINUX / "experiment.lock"
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not args.attach:
            arm.ports_available()
        if (LINUX / "active.json").exists():
            release_stale(LINUX / "active.json")
        output = RUNS / args.name
        output.mkdir(mode=0o700)
        if simulated:
            from phone import session
            board.partner = session.partner(args.phone, output, args.video,
                                            road=args.phone_road, live_bus=args.live_bus, movie=args.phone_movie,
                                            publish_ms=args.road_publish_ms)
            k28.ClusterInput = session.NoInput
        else:
            board.partner = paired(args, output)
        git = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
        code = {str(p.relative_to(ROOT)): sha256(p) for p in (ROOT / "lab").rglob("*")
                if p.is_file() and "__pycache__" not in p.parts}
        digest = hashlib.sha256(json.dumps(code, sort_keys=True).encode()).hexdigest()
        recorded = dict(utc=datetime.now(timezone.utc).isoformat(),
                        args={k: str(v) for k, v in vars(args).items()},
                        code=code, git=git, revision=f"{git[:12]}+{digest[:12]}",
                        reference="K28 P100", machine=os.uname().nodename)
        save(output / "experiment.json", recorded)
        with tempfile.TemporaryDirectory(prefix="vm-", dir=output) as temp, \
                (output / "report.txt").open("x", buffering=1) as report, redirect_stdout(report):
            root = Path(temp)
            save(LINUX / "active.json", dict(pid=os.getpid(), run=args.name, root=str(root),
                                             utc=recorded["utc"], profile=args.profile))
            try:
                experiment(cfg, args, output, root)
                if args.video is not None:
                    result = session.video_outcome(output, args.live_bus)
                    save(output / "video-outcome.json", result)
                    print("Simulated film", json.dumps(result))
                    if result["required"] and (not result["delivered"] or result["visible"] is False):
                        raise RuntimeError("Movie playback not confirmed, see video-outcome.json")
            except BaseException:
                traceback.print_exc(file=report)
                preserve_partial_traces(root, output, report)
                if (args.video is not None and not (output / "video-outcome.json").exists()
                        and (output / "video-player.json").is_file() and (output / "video-events.json").is_file()):
                    try:
                        save(output / "video-outcome.json", session.video_outcome(output, args.live_bus))
                    except (OSError, ValueError, KeyError) as error:
                        print(f"Film evidence incomplete: {error}", file=report)
                raise
            finally:
                # K28 reads the raw images until the compositor has reported.
                # Keep the original result, including a failed rendering check.
                if args.capture_ms and (output / "totals.json").is_file():
                    try:
                        import capture
                        capture.compact(output, a1_compression=args.a1_compression)
                    except (OSError, ValueError) as error:
                        print(f"Capture compression incomplete: {error}", file=report)
                        save(output / "capture-warning.json", dict(reason=str(error)))
                    if not args.raw_timeline and (output / "timeline.json").is_file():
                        try:
                            import retention
                            result = retention.compact_timeline(output)
                            if result:
                                print("Verified XZ timeline", json.dumps(result, sort_keys=True), file=report)
                        except (OSError, ValueError, lzma.LZMAError) as error:
                            print(f"Timeline compression incomplete: {error}", file=report)
                            save(output / "timeline-warning.json", dict(reason=str(error)))
                save(output / "boot-files.json", {p.name: sha256(p) for p in
                     [root / "stage.elf", root / "stage.initrd", root / "high.elf", root / "events",
                      (root if args.hpet else ROOT / "tools") / "mmi_j285_start.S"] if p.is_file()})
                for name in ("fpk.json", "lifecycle.sites", "events", "mmi_j285_start.S"):
                    if (root / name).is_file():
                        shutil.copyfile(root / name, output / name)
                (LINUX / "active.json").unlink(missing_ok=True)


if __name__ == "__main__":
    main()
