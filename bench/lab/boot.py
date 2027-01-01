"""Passive SW0088 loader and manager probes, plus an optional host HPET handoff."""
import json
import os
from pathlib import Path
import struct
import time

from bench import qmp_request, save, sha256
from loader import APP_SITE_COUNT, ELF_SHA256, FIRST, INITRD_SHA256, PROBES
import mmi_j285 as images
import mmi_j285_board as board
import mmi_j285_lab as k28


MANAGER_SITES = """
15 481a5 gss.manager.registration rax
36 1ca5369 manager.comm.begin
36 1dbcc5f ipc.manager.activate
36 1dc0333 ipc.manager.connect rdi
36 1dc0338 ipc.manager.connect.result rax
36 1dc01c3 ipc.manager.callback rdi
15 4bc6e gss.agent.enter rdi rdx rsp
15 4bce3 gss.agent.guard.begin rbx r12 rsp
15 4bce8 gss.agent.guard.end rbx r12 rsp
15 4bd86 gss.agent.match rbx r12 rsp r13
15 4be06 gss.agent.ignored rbx r12 rsp r13
"""

# Both lengths also occur with --boot-trace. Pin the full SW0088 site payload,
# including physical addresses, instruction bytes and register selectors.
MANAGER_TABLES = {
    526: "148d7fafa5524852cf736df78fdd5541cee8305091b61fbdc2b7e92e0211d00e",
    535: "98c7e1d708e14c0619bf5ce9ea057a16b7d2e3a3d259a6ab4bd62b95d27f69ca",
}


def _manager_layout(root, entries):
    path = root / "lifecycle.sites"
    if sha256(path) != MANAGER_TABLES.get(len(entries)):
        raise ValueError("Unexpected SW0088 manager table or missing display probes")
    data = path.read_bytes()
    app = k28.APP_SITES if len(entries) == 535 else ""
    sites = k28.SITES + app + k28.DISPLAY_SITES + MANAGER_SITES
    declarations = (line.split() for line in sites.splitlines() if line.strip())
    for i, (entry, declaration) in enumerate(zip(entries, declarations, strict=True)):
        _, pc, label, *regs = declaration
        va, pa, payload = struct.unpack_from("<II16x6s", data, 4 + 30*i)
        codes = bytes(255 if reg == "mem" else k28.REGISTERS.index(reg)+1 for reg in regs)
        if (va != int(pc, 16) or codes.ljust(6, b"\0") != payload
                or entry != dict(label=label, va=va, pa=pa, regs=regs)):
            raise ValueError(f"Inconsistent manager trace metadata at {i}")


def manager_probe(builder):
    def build(root, *args):
        if sha256(root / "stage.initrd") != INITRD_SHA256:
            raise ValueError("Unexpected SW0088 application image")
        # Append to the last group to preserve all indices in the observer.
        original = k28.DISPLAY_SITES
        try:
            k28.DISPLAY_SITES = original + MANAGER_SITES
            entries = builder(root, *args)
        finally:
            k28.DISPLAY_SITES = original
        _manager_layout(root, entries)
        return entries
    return build


def manager_summary(directory):
    """Measure GSS agent callbacks in host microseconds from lifecycle origin."""
    root = Path(directory)
    entries = json.loads((root / "sites.json").read_bytes())
    _manager_layout(root, entries)
    manifest = json.loads((root / "run.json").read_bytes())["sha256"]
    if (manifest["stage.initrd"] != INITRD_SHA256
            or manifest["lifecycle.sites"] != MANAGER_TABLES[len(entries)]):
        raise ValueError("Inconsistent manager run manifest")
    origin, events, totals = k28.decode(root / "lifecycle.trace", entries)
    steps = ("gss.agent.enter", "gss.agent.guard.begin", "gss.agent.guard.end", "gss.agent.match")
    outcomes = {"gss.alive.connect": "accepted", "gss.agent.ignored": "ignored"}
    counts = dict.fromkeys((*steps, *outcomes, "gss.alive.timeout"), 0)
    last, pending, slots, timeouts = {}, {}, {}, {}
    manager = None
    for event in events:
        name, us = event["name"], event["us"]
        if name not in counts:
            continue
        counts[name] += 1
        last[name] = us
        if (event["n"] != counts[name] or event["cpu"] not in (0, 2, 4, 6)
                or None in event.values()):
            raise ValueError(f"Ambiguous sample at {name}")
        if name == "gss.alive.timeout":
            slot = event["r13"]
            if slot not in range(5) or slot in timeouts:
                raise ValueError("Unexpected GSS startup timeout")
            timeouts[slot] = us
            continue
        if name == steps[0]:
            key = event["rdi"], event["rdx"]
            if not all(key) or not event["rsp"] or key in pending or manager not in (None, key[0]):
                raise ValueError("Ambiguous GSS agent entry")
            manager = key[0]
            pending[key] = [event]
            continue
        key = event["rbx"], event["r12"]
        chain = pending.get(key)
        if not chain or (us == chain[-1]["us"] and event["cpu"] != chain[-1]["cpu"]):
            raise ValueError(f"Unmatched or concurrent {name}")
        # The prologue reserves 0xa8 bytes and pushes six 64-bit registers.
        # The original accepted-site probe has no stack register.
        if name != "gss.alive.connect" and event["rsp"] + 0xd8 != chain[0]["rsp"]:
            raise ValueError("GSS callback stack changed")
        if len(chain) < len(steps):
            if name != steps[len(chain)]:
                raise ValueError(f"Unexpected GSS agent step {name}")
            chain.append(event)
            continue
        enter, before, after, match = pending.pop(key)
        slot, remainder = divmod(match["r13"] - manager - 0xb0, 0x50)
        if (name not in outcomes or slot not in range(5) or remainder or slot in slots
                or match["r13"] != event["r13"]):
            raise ValueError("Ambiguous GSS agent slot or outcome")
        slots[slot] = dict(slot=slot, outcome=outcomes[name], enter_us=enter["us"],
                           guard_begin_us=before["us"], guard_end_us=after["us"],
                           guard_us=after["us"] - before["us"], match_us=match["us"], result_us=us)
    for name, count in counts.items():
        total = totals[name]
        if (total["mismatches"] or total["count"] != count or total["last_us"] != last.get(name)
                or count and not total["translations"]):
            raise ValueError(f"Incomplete GSS agent probe {name}")
    if pending or not (slots or timeouts):
        raise ValueError("Incomplete GSS agent sequence")
    for slot, info in slots.items():
        timeout = timeouts.get(slot)
        if (info["outcome"] == "ignored") != (timeout is not None) or (
                timeout is not None and timeout >= info["result_us"]):
            raise ValueError(f"Inconsistent GSS startup outcome for slot {slot}")
        info["timeout_us"] = timeout
        info["timeout_minus_enter_us"] = None if timeout is None else timeout - info["enter_us"]
    return dict(clock="CLOCK_MONOTONIC", origin_us=origin, slots=[slots[i] for i in sorted(slots)],
                timeouts_without_callback={i: t for i, t in timeouts.items() if i not in slots})


def enable_hpet(root, elf, ram, *, apollo):
    original = images._TOOLS
    assembly = (original / "mmi_j285_start.S").read_text()
    before = "    outl %eax, %dx\n#endif\n    /* Copy the original"
    if not apollo or assembly.count(before) != 1:
        raise ValueError("Unexpected J285 adapter")
    # Set only GEN_CONF.ENABLE. The firmware retains its own HPET and watchdog logic.
    code = ("    outl %eax, %dx\n"
            "    movl 0xfed00010, %eax\n"
            "    orl $1, %eax\n"
            "    movl %eax, 0xfed00010\n"
            "#endif\n    /* Copy the original")
    (root / "mmi_j285_start.S").write_text(assembly.replace(before, code))
    try:
        images._TOOLS = root
        return images._adapter(root, elf, ram, apollo=True)
    finally:
        images._TOOLS = original


def loader_probe(builder):
    def build(root, *args):
        entries = builder(root, *args)
        path = root / "lifecycle.sites"
        data = bytearray(path.read_bytes())
        image = (root / "stage.elf").read_bytes()
        if sha256(root / "stage.elf") != ELF_SHA256 or sha256(root / "stage.initrd") != INITRD_SHA256:
            raise ValueError("Unexpected SW0088 boot image")
        if len(entries) not in (FIRST, FIRST + APP_SITE_COUNT) or entries[-1]["label"] != "gauge.selected":
            raise ValueError("Unexpected SW0088 base probe layout")
        for pc, name, regs in PROBES:
            if any(s["pa"] == pc for s in entries):
                raise ValueError("Conflicting probe")
            indices = bytes(255 if reg == "mem" else k28.REGISTERS.index(reg)+1 for reg in regs)
            entries.append(dict(label="boot." + name, va=pc, pa=pc, regs=list(regs)))
            data.extend(struct.pack("<II16s6s", pc, pc, image[pc:pc+16], indices))
        struct.pack_into("<I", data, 0, len(entries))
        path.write_bytes(data)
        with (root / "events").open("a") as out:
            out.write("hpet_ram_write\nsdhci_response4\n")
        return entries
    return build


def pin_loader(root, proc, report, *, app_trace=False):
    monitor = root / "tcg.sock"
    started = report["host_us"]
    while not monitor.is_socket():
        if proc.poll() is not None or k28.mono_us() - started > 240000:
            raise RuntimeError("Missing early QMP monitor")
        time.sleep(.002)
    cpus = qmp_request(monitor, {"execute": "query-cpus-fast"})
    tids = {cpu["cpu-index"]: cpu["thread-id"] for cpu in cpus}
    if set(tids) != {0, 2, 4, 6} or len(set(tids.values())) != 4:
        raise ValueError(f"Unexpected vCPU threads {tids}")
    tasks = Path(f"/proc/{proc.pid}/task")
    if not all((tasks / str(tid)).is_dir() for tid in tids.values()):
        raise ValueError("vCPU thread outside the x86 process")
    initial = {i: os.sched_getaffinity(tid) for i, tid in tids.items()}
    pool = sorted(set.intersection(*initial.values()))
    if len(pool) < 4 or k28.mono_us() - started > 295000:
        raise RuntimeError("Cannot apply affinity before the loader")
    shared = report["affinity"] == "shared"
    selected = {i: pool[-2 if i and shared else -1-i//2] for i in tids}
    report.update(tids=tids, selected=selected, allowed={i: sorted(m) for i, m in initial.items()})
    try:
        for i, tid in tids.items():
            os.sched_setaffinity(tid, {selected[i]})
            if os.sched_getaffinity(tid) != {selected[i]}:
                raise RuntimeError("Incorrect pinning")
        report["pinned_us"] = k28.mono_us()
        trace = root / "lifecycle.trace"
        base = FIRST + (APP_SITE_COUNT if app_trace else 0)
        tokens = [f"\n{op} {base+i} ".encode() for i, op in enumerate(("wr", "rd", "rd"), 1)]
        while k28.mono_us() - started < 540000 and proc.poll() is None:
            if trace.exists():
                with trace.open("rb") as stream:
                    prefix = stream.read(32768)
                if all(token in prefix for token in tokens):
                    report["first_block_us"] = k28.mono_us()
                    break
            time.sleep(.002)
    finally:
        restored = {}
        for i, tid in tids.items():
            try:
                if (tasks / str(tid)).is_dir():
                    os.sched_setaffinity(tid, initial[i])
                    restored[i] = os.sched_getaffinity(tid) == initial[i]
            except ProcessLookupError:
                restored[i] = False
        report.update(restored_us=k28.mono_us(), restored=restored)
        if len(restored) != 4 or not all(restored.values()):
            raise RuntimeError("The four original vCPU masks were not confirmed")


def stage_probe(original, args):
    def wait(root, proc):
        record = dict(host_us=k28.mono_us(), pid=proc.pid, affinity=args.loader_affinity,
                      observer=args.observer, accel=args.accel)
        try:
            if args.loader_affinity != "default":
                pin_loader(root, proc, record, app_trace=args.app_trace)
        finally:
            save(root.parent / "x86.json", record)
        # Nested KVM pays for each device access before STAGE2. Repeat the
        # original 10 s check while the console has no loader verdict.
        end = time.monotonic() + (60 if args.accel == "kvm" else 0)
        while True:
            try:
                return original(root, proc)
            except RuntimeError as error:
                if str(error) != "No stage 2 result from J285" or time.monotonic() > end:
                    raise
    return wait


def configure(args):
    board.load_stage = stage_probe(board.load_stage, args)
    if args.hpet:
        board._adapter = enable_hpet
    if args.manager_trace:
        k28.build_probe = manager_probe(k28.build_probe)
    if args.boot_trace:
        k28.build_probe = loader_probe(k28.build_probe)
