"""Reconcile K28 presentation, page and clock evidence for a Linux recording."""
import argparse
from collections import Counter
import hashlib
import json
import re
import statistics
from typing import TYPE_CHECKING
import zlib

if TYPE_CHECKING or __package__:
    from . import bench, capture, retention
else:
    import bench
    import capture
    import retention
import mmi_j285_lab as k28


def measure(directory):
    events, last, problems = k28.display_trace(directory, 0)
    counters = Counter(e["name"] for e in events)
    frames = [e for e in events if e["name"] == "gpu.present" and e.get("different")]
    samples = [e for e in events if e["name"] == "gpu.proof"]
    keys = Counter((e["tick"], e["frame"]) for e in samples)
    proofs = {(e["tick"], e["frame"]): e for e in samples if e.get("valid")
              and e.get("clock_source") == "matching_latch" and e["dma"] == "1350/1350"
              and e["target"] == e["scan"] and e.get("pending") == e.get("resets") == 0}
    valid = []
    for frame in frames:
        key = frame["tick"], frame["frame"]
        row = proofs.get(key)
        if (row and keys[key] == 1 and row["us"] == frame["us"] and row["ggtt"] == frame["live"]
                and 0 < row["draws"] <= frame["draws"]):
            valid.append(frame)
    deltas = [(b["us"] - a["us"]) / 1e6 for a, b in zip(frames, frames[1:])]
    gaps = [b["latch"] for a, b in zip(frames, frames[1:]) if b["latch"] != a["latch"] + 1]
    stalled = [b["latch"] for a, b in zip(frames, frames[1:])
               if b["draws"] <= a["draws"] or b["fragments"] <= a["fragments"]]
    duration = (frames[-1]["us"] - frames[0]["us"]) / 1e6 if frames else 0
    crc = [proofs[e["tick"], e["frame"]]["scan"] for e in valid]
    raw = {}
    for path in sorted([*directory.glob("scan-*.bgrx"), *directory.glob("scan-*.bgrx.zlib")]):
        name = path.name.removesuffix(".zlib")
        if name in raw:
            raise ValueError(f"Duplicate scan: {name}")
        data = capture.decode(path)
        raw[name] = {"sha256": hashlib.sha256(data).hexdigest(), "crc": f"{zlib.crc32(data):08x}"}
    console = (directory / "console").read_text(errors="replace") if (directory / "console").is_file() else ""
    result = dict(duration=duration, presented=len(frames), fps=(len(frames)-1)/duration if duration else 0,
                  valid=len(valid), dma_pages=1350*len(valid), distinct_crc=len(set(crc)),
                  switches=sum(a != b for a, b in zip(crc, crc[1:])), last=last,
                  median=statistics.median(deltas) if deltas else None,
                  p95=statistics.quantiles(deltas, n=100, method="inclusive")[94] if len(deltas)>1 else None,
                  maximum=max(deltas, default=None), missing_latches=gaps, stalled=stalled, issues=problems,
                  monotonic=bool(deltas and min(deltas)>0), counts=counters, captures=raw,
                  console={marker:console.count(marker) for marker in ["'hmi' failed to start-up", "'HMI' timeout",
                    "WATCHDOG MISSED", "Requesting reset", "Overtemperature!", "Speaker not present"]})
    result["continuous_a1"] = bool(len(valid) == len(frames) and not gaps and not stalled and not problems
        and deltas and min(deltas)>0 and max(deltas)<=2.5 and last.get("resets") == 0
        and all(x.get("pending") == x.get("resets") == 0 for x in frames))
    return result


def audio_status(directory, events):
    log = (directory / "qemu.log").read_text(errors="replace")
    console = (directory / "console").read_text(errors="replace") if (directory / "console").exists() else ""
    samples = [list(map(int, row)) for row in re.findall(
        r"APL I2C2 audio stops=(\d+) tx=(\d+) rx=(\d+)", log)]
    dac = [e["us"] for e in events if e["name"] == "audio.dac" and e.get("rax") == 1]
    alive = [e["us"] for e in events if e["name"] == "audio.alive.result" and e.get("rax") == 1]
    # Counter samples are sparse. A missing application or an idle bus cannot prove a thermal fix.
    active = bool(console and dac and alive and min(dac) < max(alive) and samples
                  and samples[-1][-1] > 0 and "'audio_player' failed to start-up" not in console)
    return dict(observed=active, last_bus_sample=samples[-1] if samples else None,
                dac_us=dac, alive_us=alive,
                thermal_messages=console.count("Overtemperature!") if active else None,
                missing_speaker=console.count("Speaker not present") if active else None,
                output_pcm="NOT TESTED")


def presentation_times(events, end):
    """Keep the original six display clocks available for comparisons with other streams."""
    filters = {"render.result": ("rax", 0), "esel.swap.result": ("rax", 1),
               "swap.result": ("rax", 1), "drm.atomic.result": ("rax", 0),
               "gpu.present": ("different", None), "gpu.proof": ("valid", True)}
    times: dict[str, list[int]] = {key: [] for key in filters}
    for e in events:
        name = e["name"]
        if name in filters and 0 <= e["us"] <= end:
            field, expected = filters[name]
            accept = bool(e[field]) if expected is None else e[field] == expected
            if accept:
                times[name].append(e["us"])
    return times


def common_window(times, limit_us=2500000, *, bounds=None):
    """Intersect all unbroken segments within the observed bounds before picking the longest."""
    if not times:
        return None
    overlap = None if bounds is None else [bounds]
    for stamps in times.values():
        if len(stamps) < 2 or any(a >= b for a, b in zip(stamps, stamps[1:])):
            return None
        segments = []
        start = stamps[0]
        for a, b in zip(stamps, stamps[1:]):
            if b - a > limit_us:
                if a > start:
                    segments.append((start, a))
                start = b
        if stamps[-1] > start:
            segments.append((start, stamps[-1]))
        if overlap is None:
            overlap = segments
            continue
        result = []
        i = j = 0
        while i < len(overlap) and j < len(segments):
            left, right = overlap[i], segments[j]
            lo, hi = max(left[0], right[0]), min(left[1], right[1])
            if hi > lo:
                result.append((lo, hi))
            if left[1] <= right[1]:
                i += 1
            else:
                j += 1
        overlap = result
    if not overlap:
        return None
    lo, hi = max(overlap, key=lambda span: span[1] - span[0])
    return dict(first_us=lo, last_us=hi, span_us=hi-lo)


def supervision(directory):
    path = directory / "console"
    text = path.read_text(errors="replace") if path.is_file() else ""
    uart = sum("WATCHDOG MISSED" in line and "IPC_UART_SERVICEBRIDGE" in line
               for line in text.splitlines())
    # One exception can emit both a diagnostic and an "encountered" line.
    tasks = set(re.findall(r"Task '([^']+)' failed with exception", text))
    tasks.update(re.findall(r"Task (\S+) encountered an exception", text))
    return dict(missing_console=not bool(text), uart_watchdog=uart,
                other_watchdog=text.count("WATCHDOG MISSED") - uart,
                hmi_startup=text.count("'hmi' failed to start-up"),
                hmi_runtime=text.count("'HMI' timeout"),
                reset_requested=text.count("Requesting reset"),
                atomic_errors=text.count("Atomic update failure"),
                exception_tasks=sorted(tasks),
                vblank_warnings=text.count("vblank timeout"))


def window_scan(directory, scan, events, origin, end):
    """Count DMA through observation.end only after checking the entire recording."""
    import video_audit

    selected: dict[str, list[dict]] = {name: [] for name in ("gpu.present", "gpu.proof", "csi.start", "csi.dma")}
    tail = []
    for row in events:
        if row["name"] in selected:
            if 0 <= row["us"] <= end:
                selected[row["name"]].append(row)
            elif row["name"] in ("gpu.present", "gpu.proof"):
                tail.append(row)
    late = video_audit.corroborate(directory, selected, origin, end)
    present, proofs = selected["gpu.present"], selected["gpu.proof"]
    active = sum(bool(p["different"]) for p in present)
    verified = sum(p["valid"] is True for p in proofs)
    # The independent device parser checks the in-window rows field by field.
    # Require the saved tail to match the raw latch and proof too, including CRCs.
    if late or tail:
        host = json.loads((directory / "host.json").read_bytes())
        if [stamp for stamp, name in host if name == "observation.end"] != [origin + end]:
            raise ValueError("Unconfirmed observation.end for teardown DMA")
        raw, _, errors = k28.display_trace(directory, origin)
        captured = [e for e in raw if e["name"] in ("gpu.present", "gpu.proof") and e["us"] > end]
        if (errors or tail != captured or len(tail) != 2 * len(late)
                or any(e["pending"] or e["resets"] for e in tail)
                or any(e["n"] != e["latch"] for e in tail if e["name"] == "gpu.present")):
            raise ValueError("Unconfirmed teardown DMA")
    if not (scan["counts"]["gpu.present"] == len(present) + len(late)
            and scan["counts"]["gpu.proof"] == len(proofs) + len(late)
            and scan["presented"] == active + len(late)
            and scan["valid"] == verified + len(late)
            and scan["dma_pages"] == scan["valid"] * 1350 and not scan["issues"]
            and 0 < active == verified == len(proofs)):
        raise ValueError("DMA counts or proof validation disagree across observation.end")
    return dict(presented=active, verified=verified, dma_pages=verified * 1350,
                total_presented=scan["presented"], total_verified=scan["valid"], trailing_dma=late)


def continuity(directory, scan, events, seconds):
    from proof import observation_issue

    health = supervision(directory)
    faults = {k:v for k,v in health.items() if v and k != "vblank_warnings"}
    evidence = dict(seconds=seconds, faults=faults, supervision=health)
    ends = [e["us"] for e in events if e["name"] == "observation.end"]
    trace = directory / "lifecycle.trace"
    issue = observation_issue(ends)
    if issue and (events or trace.is_file()):
        return dict(status="FAIL", reason=issue, **evidence)
    if not (directory / "rendering.json").is_file() or not trace.is_file():
        return dict(status="NOT TESTED", reason="No complete lifecycle evidence", **evidence)
    end = ends[0]
    with trace.open("rb") as stream:
        header = re.fullmatch(rb"origin (\d+) \d+\n", stream.readline(128))
        stream.seek(max(0, trace.stat().st_size - 128))
        footer = re.search(rb"\nend (\d+)\n\Z", stream.read())
    if not header or not footer or int(footer[1]) < int(header[1]) + end:
        return dict(status="FAIL", reason="Truncated or inconsistent lifecycle", **evidence)
    render = json.loads((directory / "rendering.json").read_bytes())
    try:
        dma = window_scan(directory, scan, events, int(header[1]), end)
    except (ValueError, KeyError, TypeError, OSError) as exc:
        return dict(status="FAIL", reason=f"DMA reconciliation failed: {exc}", **evidence)
    evidence["dma_window"] = dma
    if dma["verified"] != render.get("dma_crc_ok") or dma["verified"] != render.get("dma_crc_total"):
        return dict(status="FAIL", reason="K28 DMA totals differ within observation.end", **evidence)
    times = presentation_times(events, end)
    streams = {}
    for key, stamps in times.items():
        if len(stamps) < 2:
            return dict(status="FAIL", reason=f"Insufficient samples at {key}", **evidence)
        gaps = [b-a for a, b in zip(stamps, stamps[1:])]
        streams[key] = dict(count=len(stamps), first_us=stamps[0], last_us=stamps[-1],
                            tail_us=end-stamps[-1], min_gap_us=min(gaps), max_gap_us=max(gaps))
    common = min(s["last_us"] for s in streams.values()) - max(s["first_us"] for s in streams.values())
    timed = common >= seconds * 1000000 and all(s["min_gap_us"] > 0 and
             max(s["max_gap_us"], s["tail_us"]) <= 2500000 for s in streams.values())
    longest = common_window(times)
    passed = (timed and scan["continuous_a1"] and render["passed"] and render["complete"]
              and not faults and times["gpu.present"] == times["gpu.proof"]
              and len(times["gpu.present"]) == dma["verified"])
    return dict(status="PASS" if passed else "FAIL", common_us=max(common, 0),
                timing=timed, streams=streams, longest_timing_window=longest,
                k28_failures=render["failures"], **evidence)


def interval(directory, scan, events, seconds, whole):
    """Qualify a sustained interval separately from the original full-session verdict."""
    from proof import recorded_events

    window = whole.get("longest_timing_window")
    result = dict(status="NOT TESTED", seconds=seconds, clock="CLOCK_MONOTONIC", window=window)
    if "streams" not in whole and whole["status"] == "FAIL":
        return dict(result, status="FAIL", reason=whole["reason"])
    if "streams" not in whole or not (directory / "vehicle.json").is_file():
        return result
    result["status"] = "FAIL"
    if not window or window["span_us"] < seconds * 1000000:
        return dict(result, reason="Insufficient overlap across the six streams")
    if (whole["faults"] or scan["stalled"] or scan["missing_latches"] or scan["issues"]
            or not scan["monotonic"] or scan["valid"] != scan["presented"]):
        return dict(result, reason="Session health or presentation evidence failed")
    _, source, recorded = recorded_events(directory)
    if source != "lifecycle" or recorded != events:
        return dict(result, reason="Unconfirmed lifecycle")
    render = json.loads((directory / "rendering.json").read_bytes())
    totals = json.loads((directory / "totals.json").read_bytes())
    original = k28.render_report(directory, recorded, totals, scan["last"], scan["issues"],
                                 render["requested_s"], continuous_proof=True)
    if not original["complete"] or render != original:
        return dict(result, reason="K28 rendering report not reproduced")
    allowed = {f"{name} stopped advancing for more than 2.5s" for name in
               ("render.result", "esel.swap.result", "swap.result", "GPU draws and fragments", "DMA/CRC", "A1")}
    if set(original["failures"]) - allowed:
        return dict(result, reason="K28 failures beyond timing")
    start, stop = window["first_us"], window["last_us"]
    streams: dict[str, list[int]] = {key: [] for key in whole["streams"]}
    latches = []
    for event in recorded:
        key = event["name"]
        if key in streams and start <= event["us"] <= stop:
            if key == "gpu.present":
                if not event["different"] or event["resets"] or event["pending"]:
                    return dict(result, reason="Invalid visible latch")
                latches.append(event["latch"])
            streams[key].append(event["us"])
    if (not latches or latches != list(range(latches[0], latches[-1] + 1))
            or streams["gpu.present"] != streams["gpu.proof"]):
        return dict(result, reason="Unpaired presentation")
    details = {}
    for name, times in streams.items():
        gaps = [b - a for a, b in zip(times, times[1:])]
        if not gaps or min(gaps) <= 0 or max(gaps) > 2500000 or times[-1] - times[0] < seconds * 1000000:
            return dict(result, reason=f"Insufficient evidence at {name}")
        details[name] = dict(count=len(times), first_us=times[0], last_us=times[-1], max_gap_us=max(gaps))
    return dict(result, status="PASS", streams=details, first_latch=latches[0], last_latch=latches[-1],
                dma_pages=len(latches) * 1350, k28_reproduced=True)


ALIVE_PLUGIN = "2ede8e67a09afdae607447ff22dc934f36e68ba205f75cdf207a4a5908d098d5"
LONG_ALIVE_PLUGIN = "cda0aadd7d08328cf1f2639eb27c2a9f85d89269a5702dd5cb9bd2636af57cbe"
# SW0088 sites 98..106 (the optional application and manager tables append later).
ALIVE_SITES = "16956c1140a05eb03c5007f910fb4f172cf450a5b7ec16a8f70075b2961794f5"
ALIVE_NAMES = ("alive.publish", "alive.store", "alive.check", "alive.reset")


def slot_cycles(events, totals, end):
    """Check all seven SW0088 bytes. Do not join the last write to a future check."""
    slots = {0x37e6900 + i * 0x38: dict(checks=0, resets=0, stores=0, invalid=0) for i in range(7)}
    tags: dict[str, list[dict]] = {name: [] for name in ALIVE_NAMES}
    active: list[dict] = []
    errors = set()
    for e in events:
        name = e["name"]
        if name not in tags:
            continue
        tags[name].append(e)
        if e["us"] < 0 or (active and e["us"] < active[-1]["us"]):
            errors.add("Invalid slot chronology")
        if e["us"] <= end:
            active.append(e)
        if name == "alive.publish":
            if e["rsi"] != 101:
                errors.add("Unexpected publication")
            continue
        address = e["address"]
        if address not in slots:
            errors.add("Unexpected slot address")
            continue
        if e["us"] <= end:
            slots[address][name[6:] + "s"] += 1
        if (e["device"] != "ram" or e["pa"] != 0x2e322900 + address - 0x37e6900
                or e["size"] != 1 or e["access"] != ("rd" if name == "alive.check" else "wr")
                or e["value"] != (0 if name == "alive.reset" else 1)):
            slots[address]["invalid"] += 1
            errors.add("Invalid slot access")

    counts = {}
    for name, rows in tags.items():
        total = totals[name]
        n = total["count"]
        observed = sum(row["us"] <= end for row in rows)
        ordinals = [row["n"] for row in rows]
        if name == "alive.store":
            ordinals.sort()  # Independent writers can retire on different CPUs.
        dense = (0 < n <= 65536 and n == len(rows) and not total["mismatches"]
                 and ordinals == list(range(1, n+1))
                 and total["last_us"] == rows[-1]["us"])
        counts[name] = dict(total=n, recorded=len(rows), in_window=observed,
                            after_end=len(rows)-observed, dense=dense)
        if not dense:
            errors.add(f"Incomplete or inconsistent {name}")
    faults = {k: totals[k]["count"] for k in ("alive.failed", "alive.raise")}
    if any(faults.values()):
        errors.add("Guest reported a supervision fault")

    # Each sweep reads and clears the seven bytes before publishing. The seven
    # stores may arrive on different CPUs, even in the publication's microsecond.
    pattern = [(key, address) for address in slots for key in ("alive.check", "alive.reset")]
    publications = []
    ties = 0
    block = len(pattern) + len(slots) + 1
    for cycle, start in enumerate(range(0, len(active), block), 1):
        split = start + len(pattern)
        sweep, replies = active[start:split], active[split:start+block]
        markers = [e for e in replies if e["name"] == "alive.publish"]
        writes = [e for e in replies if e["name"] == "alive.store"]
        if ([(e["name"], e.get("address")) for e in sweep] != pattern or len(markers) != 1
                or sorted(e["address"] for e in writes) != list(slots)
                or any((e["n"]-1)//len(slots) != cycle-1 for e in writes)):
            errors.add(f"Missing, extra or unordered event at cycle {cycle}")
            break
        stamp = markers[0]["us"]
        if ((start and active[start-1]["us"] >= sweep[0]["us"]) or sweep[-1]["us"] >= stamp
                or min(e["us"] for e in writes) < stamp
                or any(a["us"] == b["us"] and a["cpu"] != b["cpu"] for a, b in zip(sweep, sweep[1:]))):
            errors.add(f"Ambiguous or inverted slot timing at cycle {cycle}")
            break
        ties += sum(e["us"] == stamp for e in writes)
        publications.append(stamp)
    if len(publications) < 2:
        errors.add("Insufficient complete cycles")
    # Intersection of the seven observed read-back spans. Exclude the initial
    # value and any partial sweep, and give no credit for a post-window read.
    coverage = None
    if not errors and len(publications) >= 3:
        first = active[block+len(pattern)-2]["us"]
        last = active[-block]["us"]
        coverage = dict(first_us=first, last_us=last, common_us=max(0, last-first))
    return dict(status="FAIL" if errors else "PASS", errors=sorted(errors), counts=counts, faults=faults,
                readback_coverage=coverage,
                slots={hex(k): v for k, v in slots.items()}, complete_sweeps=len(publications),
                subsequent_sweeps=max(0, len(publications)-1), simultaneous_writes=ties,
                first_us=active[0]["us"] if active else None, last_us=active[-1]["us"] if active else None,
                span_us=active[-1]["us"]-active[0]["us"] if active else 0,
                end_us=end, tail_us=end-active[-1]["us"] if active else None,
                max_publish_gap_us=max((b-a for a, b in zip(publications, publications[1:])), default=None),
                scope="Slot integrity only. Initial values have no observed producer. The final writes "
                      "await a future sweep. Coincident publish/store timestamps give no order.")


def verified_observer(directory):
    """Check the recorded host observer, its launch and the SW0088 slot probes."""
    import struct

    def load(name):
        return json.loads((directory / name).read_bytes())

    run = load("run.json")
    name = "mmi_j285_lifecycle.c"
    source = hashlib.sha256((directory / "observer" / name).read_bytes()).hexdigest()
    sites = (directory / "lifecycle.sites").read_bytes()
    entries = load("sites.json")
    args = load("experiment.json")["args"]
    if source == LONG_ALIVE_PLUGIN:
        duration = int(args["duration"])
        if (args["duration"] != run["options"]["duration"] or not 5 <= duration <= 14400
                or args.get("app_trace") != run["options"].get("app_trace")
                or not bench.needs_long_observer(duration, args.get("app_trace") == "True")):
            raise ValueError("Extended observer requires matching duration and trace options")
    elif source != ALIVE_PLUGIN:
        raise ValueError("Unexpected host observer source")
    if (args["name"] != directory.name or run["options"]["name"] != directory.name
            or args["trace_alive"] != "True" or args["observer"] != run["options"]["observer"]
            or run["options"]["observer"] not in ("full", "lifecycle")
            or list(zip(run["command"], run["command"][1:])).count(("-plugin", "./lifecycle.so")) != 1
            or source != run["sha256"][name]
            or hashlib.sha256(sites).hexdigest() != run["sha256"]["lifecycle.sites"]
            or hashlib.sha256(sites[4+98*30:4+107*30]).hexdigest() != ALIVE_SITES):
        raise ValueError("Unexpected host observer or slot probes")
    base = [row.split() for row in k28.SITES.splitlines() if row.strip()]
    for i in range(98, 107):
        _, pc, label, *regs = base[i]
        va, pa = struct.unpack_from("<II", sites, 4+i*30)
        if va != int(pc, 16) or entries[i] != dict(label=label, va=va, pa=pa, regs=regs):
            raise ValueError(f"Unexpected slot metadata at {i}")
    return source


def alive_slots(directory, events, reproduced):
    """Verify the host observer and report slot coverage separately from rendering."""
    from proof import recorded_events, observation_issue

    try:
        source = verified_observer(directory)
        ends = [e["us"] for e in events if e["name"] == "observation.end"]
        if issue := observation_issue(ends):
            raise ValueError(issue)
        if not reproduced:
            _, kind, raw = recorded_events(directory)
            if kind != "lifecycle" or raw != events:
                raise ValueError("Unconfirmed lifecycle")
        result = slot_cycles(events, json.loads((directory / "totals.json").read_bytes()), ends[0])
        return dict(result, observer_sha256=source, sample_limit_per_site=65536)
    except (OSError, RuntimeError, ValueError, TypeError, IndexError, KeyError) as exc:
        return dict(status="FAIL", reason=f"Unconfirmed slot evidence: {exc}")


def audit(directory, scan, seconds):
    from loader import analyze as boot
    from proof import analyze as inputs
    from sync import analyze as link

    def load(name, default):
        path = directory / name
        return json.loads(path.read_bytes()) if path.is_file() else default

    timeline = retention.timeline(directory, [])
    result = dict(run=directory.name, stage2=any(n == "stage2.observed" for _, n in load("host.json", [])),
                  audio=audio_status(directory, timeline), continuity=continuity(directory, scan, timeline, seconds))
    result["interval"] = interval(directory, scan, timeline, seconds, result["continuity"])
    if load("experiment.json", {}).get("args", {}).get("trace_alive") == "True":
        slots = alive_slots(directory, timeline, result["interval"].get("k28_reproduced"))
        if coverage := slots.get("readback_coverage"):
            coverage["spans_requested_duration"] = coverage["common_us"] >= seconds * 1000000
            window = result["interval"]["window"]
            if window:
                coverage["six_stream_timing_overlap_us"] = max(
                    0, min(coverage["last_us"], window["last_us"]) - max(coverage["first_us"], window["first_us"]))
        result["alive_slots"] = slots
    elif seconds == 1800:
        result["alive_slots"] = dict(status="NOT TESTED", reason="No --trace-alive recording")
    if load("x86.json", {}).get("affinity", "default") != "default":
        result["loader"] = boot(directory)
    if (directory / "from-ivi").exists() and (directory / "from-j285").exists():
        result["link"] = link(directory)
    if load("vehicle.json", []) and (timeline or (directory / "unobserved.json").is_file()):
        result["inputs"] = inputs(directory)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", nargs="+")
    parser.add_argument("--audit", type=int, help="Require a common rendering interval in seconds")
    args = parser.parse_args()
    if args.audit is not None and not 1 <= args.audit <= 14400:
        parser.error("Choose an interval of 1..14400 seconds")
    failed = False
    for selected in args.run:
        if not re.fullmatch(r"L\d{3,5}", selected):
            parser.error("Use a Linux recording ID")
        target = bench.RUNS / selected
        summary = measure(target)
        if args.audit:
            checks = audit(target, summary, args.audit)
            (bench.LINUX / "qa").mkdir(exist_ok=True, mode=0o700)
            bench.save(bench.LINUX / "qa" / f"{selected}-audit-{args.audit}.json", checks)
            failed |= checks["continuity"]["status"] != "PASS"
            if checks["continuity"]["status"] == "FAIL" and "reason" in checks["continuity"]:
                print(selected, "FAIL", checks["continuity"]["reason"])
                continue
            print(selected, checks["continuity"]["status"], "thermal", checks["audio"]["thermal_messages"],
                  "inputs", checks.get("inputs", {}).get("passed"), "changes", len(checks.get("link", {}).get("confirmed_changes", [])))
            continue
        bench.save(target / "scanout.json", summary)
        print(selected, json.dumps({k: v for k, v in summary.items()
                                    if k not in ("captures", "last", "counts", "stalled", "missing_latches")}))
    raise SystemExit(failed)
