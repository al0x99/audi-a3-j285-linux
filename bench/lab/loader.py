"""Classify closed SW0088 loader trials offline. Times are CLOCK_MONOTONIC µs from qemu.launch.

Validity concerns the comparison. A timeout can be valid, and a valid trial
can lack direct CPU0 samples. STAGE2 and later host markers do not certify HMI.
cpu0_late_us lists polls after both restore and the final write. A confirmed
wait needs repeated reads, including one at least a second past both events.
Unpinned trials report startup evidence only. A boot 8 marker cannot prove that
the application processors finished before handoff. That needs --boot-trace.
app_egl records the first EGL markers and the first APP0 dispatch of event
937 on that same clock. A negative event_minus_display_us means the dispatch
was observed earlier. These observations never enter the loader verdict.
"""
import argparse
from hashlib import sha256
import json
from pathlib import Path
from struct import error as StructError, unpack_from
from typing import NamedTuple


CPUS = {0, 2, 4, 6}
ELF_SHA256 = "7e1ce3ec314849efd4b226e613faa0bc0a657fc906ff55f4a5937e12ea5bc618"
INITRD_SHA256 = "8addeb04f4d9e613c29e55033336bcbf38fd2067d541064533ced1a868743f78"
# Keep the eight original C6 sites in order. APP adds nine sites before the display group.
FIRST = 515
APP_SITE_COUNT = 9
MANAGER = ("gss.manager.registration", "manager.comm.begin", "ipc.manager.activate",
           "ipc.manager.connect", "ipc.manager.connect.result", "ipc.manager.callback")
AGENT = ("gss.agent.enter", "gss.agent.guard.begin", "gss.agent.guard.end",
         "gss.agent.match", "gss.agent.ignored")
PROBES = (
    (0x403f, "hpet.entry", ("mem",)), (0x1265, "remaining", ("mem",)),
    (0x32ca, "hpet.begin", ("mem",)), (0x3330, "hpet.poll", ("mem",)),
    (0x1298, "recheck", ("mem",)), (0x12e9, "expired", ()),
    (0x12ab, "handoff", ()), (0x33d0, "error", ()),
    (0x111c, "segment.begin", ("r14", "r15", "rsi")),
    (0x1121, "segment.end", ("r14", "r15", "rax")),
    (0x358c, "lapic.icr", ("mem",)),
)
PREFIX = 512
THRESHOLD = 19_200
TIMEOUT_US = 10_000_000

# SW0088 lifecycle sites. Keep optional APP probes separate from the loader layout.
STARTUP_SITES = {
    "ipc.rte": (0x1dca450, ()),
    "start_hmi": (0x3024b, ("rdi",)),
    "egl.display": (0x1711f9e, ("rax",)),
    "egl.initialize": (0x1711fc5, ("rax",)),
    "egl.context": (0x17120b4, ("rax",)),
    "egl.bind.result": (0x17121e5, ("rsp", "rax")),
}
DISPATCH_SITES = {
    "app.event": (0x1dae0cc, ("r13", "rax", "rsp")),
    "app.target": (0x1dae14e, ("rcx", "r8", "rsi", "rsp")),
    "app.handler": (0x1dae161, ("r11", "r13", "rsp")),
    "app.return": (0x1dae164, ("r13", "rsp")),
}


class Event(NamedTuple):
    us: int
    cpu: int
    number: int
    value: int
    registers: tuple = ()


class Observation(NamedTuple):
    us: int
    line: int
    cpu: int
    name: str
    registers: tuple


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def load(path):
    return json.loads(path.read_bytes())


def probe_layout(directory, run, args):
    sites = (directory / "lifecycle.sites").read_bytes()
    entries = load(directory / "sites.json")
    count = len(entries)
    require(len(sites) == 4 + 30*count and unpack_from("<I", sites)[0] == count
            and sha256(sites).hexdigest() == run["sha256"]["lifecycle.sites"]
            and run["sha256"]["stage.elf"] == ELF_SHA256
            and run["sha256"]["stage.initrd"] == INITRD_SHA256, "Inconsistent probe or image manifest")
    base = FIRST + (APP_SITE_COUNT if args.get("app_trace") == "True" else 0)
    if args.get("boot_trace", "False") == "False":
        allowed = (MANAGER, MANAGER + AGENT) if args.get("manager_trace") == "True" else ((),)
        require(count >= base and tuple(e["label"] for e in entries[base:]) in allowed
                and not any(e["label"].startswith("boot.") for e in entries), "Unexpected boot sites")
        return count, count
    require(args["boot_trace"] == "True" and args.get("manager_trace") != "True"
            and count-base in (8, len(PROBES)), "Invalid boot layout")
    register_ids = {"mem": 255, "rax": 1, "rsi": 6, "r14": 13, "r15": 14}
    for i, (pc, name, regs) in enumerate(PROBES[:count-base], base):
        codes = bytes(register_ids[r] for r in regs).ljust(6, b"\0")
        require(unpack_from("<II16x6s", sites, 4 + 30*i) == (pc, pc, codes)
                and entries[i] == dict(label="boot." + name, va=pc, pa=pc, regs=list(regs)),
                f"Incorrect probe at {i}")
    return base, count


def lifecycle(directory, base=FIRST, count=523, *, diagnostic=False, startup_trace=None):
    rows = (directory / "lifecycle.trace").read_text().splitlines()
    require(rows and rows[-1].startswith("end "), "Missing lifecycle end")
    start, origin, cap = rows[0].split()
    finish, end = rows[-1].split()
    origin, end = int(origin), int(end)
    require((start, cap, finish) == ("origin", str(PREFIX), "end"), "Incomplete lifecycle trace")
    boot, sums = {}, {}
    events = {site: [] for site in range(FIRST, FIRST + count-base)}
    for row in rows[1:-1]:
        kind, index, *args = row.split()
        site = int(index)
        if kind == "boot":
            stamp, = args
            require(site in CPUS | {8} and site not in boot and origin <= int(stamp) <= end,
                    "Invalid boot marker")
            boot[site] = int(stamp)
        elif kind == "sum":
            require(site == len(sums) and len(args) == 4, "Missing or duplicate summary")
            sums[site] = tuple(map(int, args))
        elif kind not in ("rd", "wr", "pc"):
            raise ValueError("Unexpected lifecycle record")
        elif not 0 <= site < count:
            raise ValueError("Invalid lifecycle index")
        elif site >= base:
            site = FIRST + site - base
            stamp, cpu, number = map(int, args[:3])
            require(cpu in CPUS and origin <= stamp <= end, f"Invalid CPU or time at {site}")
            value = 0
            registers = ()
            if site <= 519 or site == 525:
                va, size, data, pa, _ = args[3:]
                address = "110a4" if site in (516, 519) else "fed000f0"
                if site == 525:
                    address = "fee00300"
                value = int(data, 16)
                require(kind == ("wr" if site in (516, 525) else "rd") and va == pa == address
                        and size == "4" and 0 <= value < 2**32, f"Invalid access at {site}")
            else:
                require(kind == "pc" and len(args) == 3 + len(PROBES[site-FIRST][2]), f"Invalid PC at {site}")
                registers = tuple(int(v, 16) for v in args[3:])
            events[site].append(Event(stamp, cpu, number, value, registers))
    require(len(sums) == count and CPUS <= boot.keys(), "Missing summaries or CPU entries")
    for site, samples in events.items():
        total, last, translated, rejected = sums[site + base-FIRST]
        numbers = sorted(e.number for e in samples)
        prefix = min(total, PREFIX) if site == 518 or (diagnostic and site in (517, 519)) else total
        latest = max((e.us for e in samples), default=0)
        require(not rejected and (total == 0 or translated > 0) and total >= len(numbers) >= prefix
                and numbers[:prefix] == list(range(1, prefix + 1))
                and len(set(numbers)) == len(numbers) and (not numbers or numbers[-1] <= total)
                and latest <= last <= end and (last == latest or total > prefix),
                f"Inconsistent summary at {site}")
        samples.sort(key=lambda e: e.us)
    if diagnostic:
        if startup_trace is not None:
            startup_trace.update(rows=rows, sums=sums)
        return origin, end, boot, events, {i: sums[i + base-FIRST][0] for i in events}
    require(not events[520] and not events[522], "Loader expiry or error")
    require(len(events[515]) == 1 and events[517] and events[518], "Missing loader probes")
    return origin, end, boot, events, sums[518 + base-FIRST]


def affinity(record, launch, events):
    mode = record["affinity"]
    keys = {str(cpu) for cpu in CPUS}
    require(mode in ("spread", "shared") and record["accel"] == "tcg"
            and all(record[k].keys() == keys for k in ("allowed", "tids", "selected", "restored"))
            and len(set(record["tids"].values())) == 4
            and all(type(t) is int and t > 0 for t in record["tids"].values())
            and all(v is True for v in record["restored"].values()), "Unconfirmed vCPU affinity")
    pool = sorted(set.intersection(*(set(mask) for mask in record["allowed"].values())))
    require(len(pool) >= 4, "Insufficient shared CPU mask")
    expected = {str(i): pool[-2 if mode == "shared" and i else -1-i//2] for i in CPUS}
    require(record["selected"] == expected, "Incorrect pinning")
    first = events[516][0]
    begin, poll = events[517][0], events[518][0]
    host, pinned, block, restored = (record[k + "_us"] for k in ("host", "pinned", "first_block", "restored"))
    require(all(type(t) is int for t in (host, pinned, block, restored))
            and launch <= host <= pinned < events[515][0].us and first.cpu == begin.cpu == poll.cpu
            and first.us <= begin.us <= poll.us <= block <= restored <= launch + 550_000,
            "Invalid affinity window or first block")
    return pinned, block, restored


def storage(directory, enabled):
    rows = [r.strip() for r in (directory / "trace").read_text().splitlines()]
    select = rows.index("sdhci_send_command CMD07 ARG[0x55aa0000]")
    enable = "hpet_ram_write enter hpet_ram_writel at 0x10 = 0x1"
    writes = [r for r in rows if r.startswith("hpet_ram_write")]
    require(writes == ([enable] if enabled else [])
            and rows[select+1] == "sdhci_response4 RSPREG[31..0]=0x00000700"
            and (not enabled or rows[select+2] == enable), "CMD07 or HPET configuration mismatch")
    # Earlier CMD08 commands are unrelated. A successful boot may also select the card again.
    tail = rows[select+2+int(enabled):]
    if not tail:
        return False
    require(tail[:3] == ["sdhci_send_command CMD08 ARG[0x00000000]",
                         "sdhci_response4 RSPREG[31..0]=0x00000900",
                         "sdhci_adma_transfer_completed"], "Missing CMD08 response or ADMA")
    return True


def wait_cycles(events, writes, zero, handoff):
    # Prefix sampling is global. Past it, a missing 518 says nothing about a particular CPU.
    prefix_end = max(e.us for e in events[518] if e.number <= PREFIX)
    remaining = {cpu: w.value for cpu, w in writes.items()}
    require({e.cpu for e in events[517]} == {i for i in CPUS if remaining[i]}, "Missing or extra wait")
    active, ticks = {}, {}
    crossings = []
    # A poll and its recheck can share the same microsecond. Keep the site and sample order.
    for stamp, site, event in sorted((e.us, i, e) for i in (517, 518, 519) for e in events[i]):
        cpu, value = event.cpu, event.value
        require(remaining[cpu] and writes[cpu].us <= stamp and (cpu != 0 or not handoff or stamp <= handoff),
                "Wait outside loader interval")
        if site == 517:
            require(cpu not in active, "Overlapping waits")
            active[cpu], ticks[cpu] = value, 0
        elif site == 518:
            require(cpu in active and ticks[cpu] < THRESHOLD, "Poll outside wait")
            ticks[cpu] = (value - active[cpu]) % 2**32
        else:
            require(cpu in active and value <= remaining[cpu] and (value or stamp >= zero)
                    and (stamp >= prefix_end or ticks[cpu] >= THRESHOLD), "Invalid recheck")
            if cpu == 0 and ticks[cpu] >= THRESHOLD:
                crossings.append(ticks[cpu])
            del active[cpu]
            remaining[cpu] = value
    require(not handoff or not remaining[0], "Handoff before CPU0 read zero")
    return crossings


def settings(directory):
    args = load(directory / "experiment.json")["args"]
    x86 = load(directory / "x86.json")
    run = load(directory / "run.json")
    files = load(directory / "boot-files.json")
    base, count = probe_layout(directory, run, args)
    trace = (directory / "events").read_bytes()
    required = {b"hpet_ram_write", b"sdhci_send_command", b"sdhci_response4", b"sdhci_adma_transfer_completed"}
    require(sha256(trace).hexdigest() == files["events"] and required <= set(trace.splitlines())
            and all(files[k] == run["sha256"][k] for k in ("stage.elf", "stage.initrd")),
            "Inconsistent probe or boot manifest")
    require(args["hpet"] in ("True", "False") and args["boot_trace"] == "True"
            and args["standalone"] == "True" and args["input"] == "False" and "tcg,thread=multi" in run["command"]
            and args["loader_affinity"] == x86["affinity"] and args["timing"] == "window"
            and args["observer"] == x86["observer"] == "full" and args["accel"] == x86["accel"],
            "Inconsistent trial settings")
    return x86, args["hpet"] == "True", base, count


def _analyze(directory):
    x86, enabled, base, count = settings(directory)
    origin, end, boot, events, (total, last, _, _) = lifecycle(directory, base, count)
    marks = load(directory / "host.json")
    host = {name: t for t, name in marks}
    launch = host["qemu.launch"]
    require(len(host) == len(marks) and marks[0][1] == "qemu.launch" and 0 < launch <= origin
            and all(type(t) is int and t <= end for t in host.values())
            and list(host.values()) == sorted(host.values()), "Invalid host times")
    entry, = events[515]
    entries = sorted(CPUS, key=boot.get)
    sequence = events[516]
    writes = {e.cpu: e for e in sequence}
    require(entry.cpu == 0 and entry.us < boot[entries[0]] and len({boot[i] for i in CPUS}) == 4
            and boot[entries[-1]] < sequence[0].us and writes.keys() == CPUS
            and [e.value for e in sequence] == [3, 2, 1, 0]
            and [e.number for e in sequence] == [1, 2, 3, 4] and len({e.us for e in sequence}) == 4,
            "Invalid loader entries or 516 order")
    pinned, block, restored = affinity(x86, launch, events)
    advanced = storage(directory, enabled)
    stage = host.get("stage2.observed")
    console = (directory / "console").read_bytes()
    timeout = b"RuntimeError: No stage 2 result from J285" in (directory / "report.txt").read_bytes()
    require(bool(stage) == (b"sifsloader: Throughput (effct)" in console)
            and b"Failed to load image STAGE2" not in console
            and b"ivfs_server.ifsloader encountered an exception" not in console, "Conflicting STAGE2 evidence")
    zero = sequence[-1].us
    handoff = events[521][0].us if events[521] else None
    require((not handoff and 8 not in boot and not advanced) or
            (len(events[521]) == 1 and events[521][0].cpu == 0 and advanced and 8 in boot
             and zero <= handoff < boot[8] <= end), "Inconsistent handoff, boot 8 or SDHCI")
    if stage:
        require(not timeout and handoff and marks[1][1] == "stage2.observed"
                and max(restored, boot[8]) < stage <= launch + TIMEOUT_US,
                "Invalid STAGE2 time")
    else:
        # load_stage starts its ten-second deadline only after pin_loader returns.
        require(timeout and len(host) == 1 and end - restored >= TIMEOUT_US, "Unproven host timeout")
    crossings = wait_cycles(events, writes, zero, handoff)
    starts, polls, checks = ([e for e in events[i] if e.cpu == 0] for i in (517, 518, 519))
    min_step = min(((b.value - a.value) % 2**32 for a, b in zip(starts, starts[1:])), default=None)
    require(min_step is None or min_step >= THRESHOLD, "Insufficient ticks between CPU0 waits")
    released = max(restored, zero)
    late = [p.us - launch for p in polls if p.us > released]
    counter = {e.value for site in (515, 517, 518) for e in events[site]}
    require(enabled == (len(counter) > 1), "HPET motion disagrees with configuration")
    if stage:
        classification = "stage2_cpu0_last"
        if starts:
            classification = "stage2_threshold" if crossings else "stage2_threshold_unobserved"
    elif not enabled and len(starts) == 1 and not checks and not handoff:
        observed = len(polls) >= 2 and polls[-1].us >= released + 1_000_000
        classification = "timeout_hpet_wait" if observed else "timeout_no_late_cpu0"
    else:
        classification = "timeout_other"
    return dict(run=directory.name, valid=True, classification=classification, hpet=enabled,
                affinity=x86["affinity"], outcome="stage2" if stage else "timeout",
                entry_order="".join(map(str, entries)), write_order="".join(map(str, writes)),
                cpu0_remaining=writes[0].value, cpu0_last=not writes[0].value,
                delta_us=writes[0].us - max(writes[i].us for i in CPUS - {0}),
                pinned_us=pinned - launch, first_block_us=block - launch, restored_us=restored - launch,
                hpet_entry=entry.value, cpu0_write_us=writes[0].us - launch,
                zero_us=zero - launch, cpu0_waits=len(starts), cpu0_rechecks=len(checks),
                cpu0_last_recheck=checks[-1].value if checks else None, cpu0_min_begin_ticks=min_step,
                cpu0_polls=len(polls), cpu0_late_us=late, cpu0_threshold_ticks=crossings,
                total_polls=total, last_poll_us=last - launch, end_us=end - launch,
                handoff_us=handoff - launch if handoff else None,
                boot8_us=boot[8] - launch if 8 in boot else None, stage2_us=stage - launch if stage else None,
                after_stage2_us={k: v - launch for k, v in host.items() if stage and v > stage},
                hmi="not_assessed")


def segment_times(events, launch, handoff):
    # 0x111c calls the unpacker. At 0x1121 EAX is the consumed byte count, not the destination.
    segments = {}
    for event in events[523]:
        index, group, address = event.registers
        require(0 <= index < 56 and index not in segments and group == event.cpu // 2
                and 0 <= address < 2**32, "Invalid segment start")
        if index == 54:
            require(group == 2 and address == 0x2e96f000, "Unexpected SW0088 segment 54")
        segments[index] = dict(index=index, cpu=event.cpu, group=group, destination=address,
                               begin_us=event.us-launch, end_us=None, duration_us=None)
    for event in events[524]:
        index, group, consumed = event.registers
        row = segments[index]
        elapsed = event.us - launch - row["begin_us"]
        require(row["end_us"] is None and (event.cpu, group) == (row["cpu"], row["group"])
                and elapsed >= 0, "Inconsistent segment return")
        row.update(end_us=event.us-launch, duration_us=elapsed, consumed_bytes=consumed & 0xffffffff)
    finished = [s for s in segments.values() if s["end_us"] is not None]
    return dict(started=len(segments), returned=len(finished), segment54=segments.get(54),
                slowest=sorted(finished, key=lambda s: s["duration_us"], reverse=True)[:4],
                open_at_handoff=sorted(i for i, s in segments.items() if s["begin_us"] <= handoff-launch
                                       and (s["end_us"] is None or s["end_us"] > handoff-launch))
                if handoff else None,
                missing_returns=sorted(i for i, s in segments.items() if s["end_us"] is None),
                never_started=sorted(set(range(56)) - segments.keys()))


def barrier(events, totals, boot, launch):
    if not events:
        return dict(ap_wait="unobserved", expired_before_handoff=None)
    require(len(events[515]) == 1 and events[515][0].cpu == 0, "Missing HPET entry")
    for i in (520, 521):
        require(len(events[i]) <= 1 and all(e.cpu == 0 and e.us >= boot[0] for e in events[i]),
                f"Invalid CPU0 marker at {i}")
    writes = sorted(events[516], key=lambda e: e.number)
    require(len({e.cpu for e in writes}) == len(writes)
            and all(boot[e.cpu] <= e.us and e.value == 4-e.number for e in writes)
            and all(a.us <= b.us for a, b in zip(writes, writes[1:])), "Invalid AP barrier writes")
    expired = events[520][0].us if events[520] else None
    handoff = events[521][0].us if events[521] else None
    require((8 not in boot or handoff and handoff <= boot[8])
            and (not expired or not handoff or expired <= handoff), "Invalid handoff order")
    cpu0 = next((e for e in writes if e.cpu == 0), None)
    if expired or handoff:
        require(cpu0 and cpu0.us <= (expired or handoff), "Missing CPU0 barrier write")
    if expired:
        require(cpu0.value > 0 and totals[519] >= 1000, "Unconfirmed CPU0 expiry")
    elif handoff:
        require(len(writes) == 4 and writes[-1].us <= handoff, "Premature handoff without expiry")
    state = "expired" if expired else "completed" if handoff else "no_handoff"
    waiting = bool(cpu0.value) if cpu0 else None
    before_handoff = {e.cpu for e in writes if handoff and e.us <= handoff}
    result = dict(ap_wait=state, expired_before_handoff=bool(expired) if handoff else None,
                  expiry_us=expired-launch if expired else None, handoff_us=handoff-launch if handoff else None,
                  cpu0_wait_required=waiting,
                  cpu0_barrier_us=(expired or handoff)-cpu0.us if expired or handoff else None,
                  writes=[dict(cpu=e.cpu, us=e.us-launch, remaining=e.value) for e in writes],
                  unfinished_at_handoff=sorted(CPUS - before_handoff) if handoff else None,
                  missing_writes=sorted(CPUS - {e.cpu for e in writes}), loader_error=bool(events[522]),
                  all_cpu_rechecks=totals[519], sampled_rechecks=len(events[519]))
    if 523 in events:
        result["segments"] = segment_times(events, launch, handoff)
        result["icr"] = [dict(cpu=e.cpu, us=e.us-launch, value=e.value,
                              init_others=(e.value & 0xc0700) == 0xc0500) for e in events[525]]
    return result


def startup_samples(directory, app_trace, origin, end, rows, sums):
    """Require complete PC coverage before associating observations across probes."""
    expected = STARTUP_SITES | (DISPATCH_SITES if app_trace else {})
    binary = (directory / "lifecycle.sites").read_bytes()
    register_ids = "rax rbx rcx rdx rdi rsi rsp r8 r9 r11 r12 r13 r14 r15".split()
    sites = {}
    for i, site in enumerate(load(directory / "sites.json")):
        name = site["label"]
        if name not in expected:
            continue
        va, regs = expected[name]
        codes = bytes(register_ids.index(r) + 1 for r in regs).ljust(6, b"\0")
        require(name not in sites.values() and site["va"] == va and site["regs"] == list(regs)
                and unpack_from("<II16x6s", binary, 4 + 30*i) == (va, site["pa"], codes),
                f"Unexpected startup probe {name}")
        sites[i] = name
    require(set(sites.values()) == expected.keys(), "Missing startup probes")
    samples = {name: [] for name in expected}
    numbers = {name: set() for name in expected}
    previous = {}
    prefixes = tuple(f"pc {i} " for i in sites)
    for line, row in enumerate(rows, 1):
        if not row.startswith(prefixes):
            continue
        _, index, *fields = row.split()
        name = sites[int(index)]
        try:
            stamp, cpu, n = map(int, fields[:3])
            regs = tuple(int(v, 16) for v in fields[3:])
        except ValueError:
            raise ValueError(f"Unreadable {name} sample at line {line}") from None
        require(cpu in CPUS and previous.get(cpu, origin) <= stamp <= end
                and len(regs) == len(expected[name][1]) and all(0 <= v < 2**64 for v in regs)
                and 1 <= n <= sums[int(index)][0] and n not in numbers[name],
                f"Invalid {name} sample at line {line}")
        previous[cpu] = stamp
        numbers[name].add(n)
        samples[name].append(Observation(stamp, line, cpu, name, regs))
    for i, name in sites.items():
        total, last, translated, rejected = sums[i]
        samples[name].sort()
        require(not rejected and (not total or translated > 0) and total == len(numbers[name])
                and last == (samples[name][-1].us if total else 0), f"Incomplete {name} coverage")
    return samples


def app_egl_timing(directory, app_trace, launch, origin, end, **trace):
    warnings = []
    times = dict.fromkeys(STARTUP_SITES | DISPATCH_SITES)
    lines = {}
    result = dict(queue=0, event_id=937, first_us=times, trace_lines=lines, event_minus_display_us=None,
                  handler_to_return_us=None, bind_result=None, warnings=warnings)
    try:
        samples = startup_samples(directory, app_trace, origin, end, **trace)
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, StructError) as exc:
        warnings.append(str(exc))
        return result

    def record(sample):
        times[sample.name], lines[sample.name] = sample.us - launch, sample.line

    for name in STARTUP_SITES:
        if samples[name]:
            record(samples[name][0])
        else:
            warnings.append(f"{name} not observed")
    if samples["egl.bind.result"]:
        result["bind_result"] = samples["egl.bind.result"][0].registers[-1]
    if not app_trace:
        warnings.append("APP probes disabled")
        return result

    # Probe counters are global. A handler can migrate CPUs and other queues
    # can return meanwhile. Only follow the next operations on this stack.
    matches = [e for e in samples["app.event"] if e.registers[:2] == (0, 937)]
    if not matches:
        warnings.append("APP0 event 937 not observed")
        return result
    event = matches[0]
    if any(e.us == event.us and e.cpu != event.cpu for e in matches[1:]):
        warnings.append("Ambiguous first APP0 event 937")
        return result
    stack = event.registers[-1]
    dispatch = sorted(e for name in DISPATCH_SITES for e in samples[name]
                      if e.registers[-1] == stack and (e.us > event.us or
                         e.us == event.us and (e.cpu != event.cpu or e.line >= event.line)))
    ties = {a.us for a, b in zip(dispatch, dispatch[1:]) if a.us == b.us and a.cpu != b.cpu}
    for i, name in enumerate(DISPATCH_SITES):
        if i >= len(dispatch):
            warnings.append(f"{name} not observed for APP0 event 937")
            break
        sample = dispatch[i]
        stamp, _, _, label, regs = sample
        queue = regs[1] if label == "app.handler" else regs[0]
        if (not stack or label != name or queue or (i == 0 and sample != event)
                or stamp in ties):
            warnings.append(f"Ambiguous {name} for APP0 event 937")
            break
        record(sample)
    if times["app.event"] is not None and times["egl.display"] is not None:
        delta = times["app.event"] - times["egl.display"]
        result["event_minus_display_us"] = delta
        if not delta:
            warnings.append("APP0 and EGL order unresolved at microsecond resolution")
    if times["app.return"] is not None:
        result["handler_to_return_us"] = times["app.return"] - times["app.handler"]
    return result


def startup(directory):
    args = load(directory / "experiment.json")["args"]
    run = load(directory / "run.json")
    require(args["name"] == run["options"]["name"] == directory.name, "Mismatched run identity")
    base, count = probe_layout(directory, run, args)
    trace = {}
    origin, end, boot, events, totals = lifecycle(directory, base, count, diagnostic=True, startup_trace=trace)
    marks = load(directory / "host.json")
    launch, = (t for t, name in marks if name == "qemu.launch")
    stages = [t for t, name in marks if name == "stage2.observed"]
    require(0 < launch <= origin <= end and len(stages) <= 1
            and (8 not in boot or boot[0] <= boot[8])
            and (not stages or 8 in boot and boot[8] <= stages[0] <= end), "Invalid startup times")
    console = (directory / "console").read_bytes()
    error = b"CheckSuccess failed with error 163" in console.splitlines()
    require(bool(stages) == (b"sifsloader: Throughput (effct)" in console), "Conflicting STAGE2 evidence")
    details = barrier(events, totals, boot, launch)
    if stages:
        outcome = "stage2"
    elif 8 not in boot:
        outcome = "no_boot8"
    else:
        outcome = "boot8_checksuccess_163" if error else "boot8_no_stage2"
    return dict(run=directory.name, valid=True, classification=outcome, checksuccess_163=error,
                clock="CLOCK_MONOTONIC", origin="qemu.launch", boot_probe_base=base if events else None,
                entries_us={i: boot[i]-launch for i in sorted(CPUS)},
                boot8_us=boot[8]-launch if 8 in boot else None,
                cpu0_to_boot8_us=boot[8]-boot[0] if 8 in boot else None,
                stage2_us=stages[0]-launch if stages else None, end_us=end-launch,
                app_egl=app_egl_timing(directory, args.get("app_trace") == "True", launch, origin, end, **trace),
                **details)


def analyze(directory: Path, *, diagnostic=False) -> dict:
    try:
        if diagnostic or load(directory / "experiment.json")["args"].get("loader_affinity", "default") == "default":
            return startup(directory)
        return _analyze(directory)
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError) as exc:
        return dict(run=directory.name, valid=False, classification="invalid", error=str(exc))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--startup", action="store_true", help="Report startup timings even on pinned C6 trials")
    parser.add_argument("directory", nargs="+", type=Path)
    args = parser.parse_args()
    results = [analyze(path, diagnostic=args.startup) for path in args.directory]
    print(json.dumps(results, allow_nan=False))
    raise SystemExit(0 if all(row["valid"] for row in results) else 1)
