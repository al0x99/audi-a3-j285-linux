"""Inspect C44 scan costs in a closed J285 run. No runtime or health verdict.

    python3 -B -m lab.scan_cost L109 --frame 1565 --frame 2882
    python3 -B -m lab.scan_cost L109 --all-visible

Clock domains are independent. Console differences use guest microseconds.
Cost rows use host monotonic microseconds except virtual_* and late_ns.
Read includes DMA, verification and snapshot. Snapshot includes the write.
A BQL exit batch, when present, uses host ns except cpu_* and virtual_*.
Surface write windows cover consecutive recorded accesses, even without
a visible latch. Counter changes alone cannot identify a driver transaction.
The JSON retains negative examples, including scans with no atomic message.
The visible groups use every verified latch. Atomic events and --frame selections
are listed by default. Zero exit means the report parsed,
including an archive without the optional probe. Invalid input exits 2.
"""
import argparse
from bisect import bisect_left
from collections import Counter, defaultdict, namedtuple
from hashlib import sha256
import json
from operator import attrgetter
from pathlib import Path
import re
from statistics import median


if __package__:
    from . import retention, scanout
else:
    import retention
    import scanout


EVIDENCE_ERRORS = (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError)
RUNS = Path(__file__).resolve().parents[1] / ".local-mmi/linux/runs"
FIELDS = """source reg start_us scan_us cpu_us period_us between_us prev_report_us
virtual_start_ns virtual_delta_ns late_ns frame_before frame due_frame line_start
line_end flip_pending read_offset_us read_us dma_us verify_us snapshot_us write_offset_us
write_us write_failed checkpoint_us prev_line line_frame line_age_us prev_count
count_age_us arm_age_us""".split()
PHASES = ("cpu_us period_us between_us prev_report_us read_us dma_us "
          "verify_us snapshot_us write_us checkpoint_us").split()
OPTIONAL = set(PHASES + "read_offset_us write_offset_us line_age_us count_age_us arm_age_us".split())
COUNTERS = "ticks missed vblank vack vmerged arms latches".split()
ATOMIC = re.compile(r"Atomic update failure on pipe (\w+) \(start=(\d+) end=(\d+)\) time (\d+) us")
LINES = re.compile(r"min (\d+), max (\d+), scanline start (\d+), end (\d+)")
STAMP = re.compile(r"\[(\d+)\.(\d{1,6})\]")


PIPEDSL, FRMCOUNT, PLANE_SURF = 0x70000, 0x70040, 0x7019c
BQL_REGS = {PIPEDSL: "pipedsl", FRMCOUNT: "frmcount", PLANE_SURF: "arm"}
BQL_LIMIT = 131072
Bql = namedtuple("Bql", """seq cpu reg value owned before_ns acquired_ns done_ns cpu_before_ns
                          cpu_acquired_ns cpu_done_ns virtual_acquired_ns virtual_done_ns""")


def parse_bql(stream, launch_us, maxcpus):
    """The exit notifier emits one sealed batch. No prefix, including a full buffer, is evidence."""
    header = b"APL bql1_fields " + " ".join(Bql._fields).encode() + b"\n"
    active = closed = False
    rows, last = [], {}
    for line, text in enumerate(stream, 1):
        if not active and not text.startswith(b"APL bql1"):
            continue
        if closed:
            raise ValueError(f"Data after BQL footer at qemu.log:{line}")
        if not active:
            if text != header:
                raise ValueError(f"Missing or invalid BQL header at qemu.log:{line}")
            active = True
            continue
        footer = re.fullmatch(rb"APL bql1_end rows=(\d{1,6}) dropped=(\d{1,20})\n", text)
        if footer:
            count, dropped = map(int, footer.groups())
            if not rows or count != len(rows) or dropped:
                raise ValueError(f"Incomplete BQL batch: {len(rows)} recorded, {count} declared, {dropped} dropped")
            active, closed = False, True
            continue
        if len(rows) >= BQL_LIMIT or not re.fullmatch(rb"APL bql1(?: (?:\d{1,19}|-1)){13}\n", text):
            raise ValueError(f"Malformed or overflowing BQL batch at qemu.log:{line}")
        e = Bql(*map(int, text.split()[2:]))
        prior = last.get(e.cpu)
        cpu = [v for v in e[8:11] if v != -1]
        # before_ns can precede another CPU's completed access. The protected
        # regions themselves are serialized, as are all calls on a given vCPU.
        if (e.seq != len(rows)+1 or not 0 <= e.cpu < maxcpus or e.reg not in BQL_REGS
                or not 0 <= e.value < 1 << 32 or e.owned not in (0, 1) or max(e) >= 1 << 63
                or not launch_us*1000 <= e.before_ns <= e.acquired_ns <= e.done_ns
                or not 0 <= e.virtual_acquired_ns <= e.virtual_done_ns or cpu != sorted(cpu)
                or prior and (prior.done_ns > e.before_ns or cpu and prior.cpu_done_ns > cpu[0])
                or rows and (rows[-1].done_ns > e.acquired_ns
                             or rows[-1].virtual_done_ns > e.virtual_acquired_ns)):
            raise ValueError(f"Inconsistent BQL access at qemu.log:{line}")
        rows.append(e)
        last[e.cpu] = e
    if active:
        raise ValueError("Missing BQL footer")
    return rows


def bql_detail(e, row, present):
    def phase(us):
        # The device timestamps are truncated to microseconds. Do not assign
        # an edge in the same microsecond to either side of the boundary.
        lo, hi = us*1000, us*1000+999
        if hi < e.before_ns:
            return "not_started"
        if lo > e.done_ns:
            return "completed"
        if e.before_ns <= lo and hi < e.acquired_ns:
            return "already_owned" if e.owned else "acquiring"
        if e.acquired_ns <= lo and hi < e.done_ns:
            return "inside"
        return "edge"

    def interval(begin, end, cpu_begin, cpu_end):
        elapsed = end-begin
        cpu = cpu_end-cpu_begin if min(cpu_begin, cpu_end) >= 0 else None
        return dict(wall_ns=elapsed, thread_ns=cpu, wall_minus_thread_ns=None if cpu is None else elapsed-cpu)

    return dict(**e._asdict(), role=BQL_REGS[e.reg],
                pre_access=interval(e.before_ns, e.acquired_ns, e.cpu_before_ns, e.cpu_acquired_ns),
                acquisition_ns=None if e.owned else e.acquired_ns-e.before_ns,
                inside=interval(e.acquired_ns, e.done_ns, e.cpu_acquired_ns, e.cpu_done_ns),
                virtual_inside_ns=e.virtual_done_ns-e.virtual_acquired_ns,
                at_start=phase(row["start_us"]), at_present=phase(present), at_end=phase(row["end_us"]))


def bql_window(by_reg, by_cpu, row, sample):
    """Match the device's last completed accesses, never the one doing the catch-up."""
    lo, hi = row["start_us"]*1000, row["end_us"]*1000
    overlap = []
    for series in by_cpu.values():
        i = bisect_left(series, lo, key=attrgetter("done_ns"))
        while i < len(series) and series[i].before_ns < hi+1000:
            overlap.append(series[i])
            i += 1
    trigger = None
    virtual = row["virtual_start_ns"]
    if row["source"] in ("read", "write") and row["reg"] in BQL_REGS:
        candidates = [e for e in overlap if e.reg == row["reg"] and e.acquired_ns < lo+1000
                      and e.done_ns >= hi and e.virtual_acquired_ns <= virtual
                      and e.virtual_done_ns >= virtual + row["virtual_delta_ns"]]
        if len(candidates) != 1:
            raise ValueError("Missing or ambiguous BQL catch-up")
        trigger, = candidates
        if trigger.reg == FRMCOUNT and trigger.value != row["frame"]:
            raise ValueError("Mismatched FRMCOUNT catch-up")

    related = {e.seq: e for e in overlap}
    result = dict(trigger=trigger.seq if trigger else None, overlap=sorted(related),
                  current_history=sample["arm_to_frmcount_us"] is not None)
    for reg, key, value in ((PLANE_SURF, "arm", sample["live"]), (PIPEDSL, "line", row["prev_line"]),
                            (FRMCOUNT, "count", row["prev_count"])):
        series = by_reg[reg]
        i = (bisect_left(series, trigger.seq, key=attrgetter("seq")) if trigger
             else bisect_left(series, lo+1000, key=attrgetter("done_ns")))
        age = row[key+"_age_us"]
        if not i or age is None:
            raise ValueError(f"No preceding {BQL_REGS[reg]}")
        previous = series[i-1]
        stamp = lo-age*1000
        # APL present reports the GGTT page, not the low PLANE_SURF flags.
        observed = previous.value & ~4095 if reg == PLANE_SURF else previous.value
        if (observed != value or previous.virtual_done_ns > virtual
                or not (previous.acquired_ns < stamp+1000 and previous.done_ns >= stamp)):
            raise ValueError(f"Inconsistent {BQL_REGS[reg]} value or timestamp")
        result[BQL_REGS[reg]] = previous.seq
        related[previous.seq] = previous
        if reg == FRMCOUNT:
            # Never search beyond the immediate successor for a matching counter.
            following = series[i] if i < len(series) else None
            result["next_frmcount"] = following.seq if following else None
            result["next_is_frame"] = following.value == row["frame"] if following else None
            if following:
                if following != trigger and (following.acquired_ns < hi
                                             or following.virtual_acquired_ns < virtual + row["virtual_delta_ns"]):
                    raise ValueError("FRMCOUNT inside a different scan callback")
                related[following.seq] = following
    result["accesses"] = [bql_detail(related[n], row, sample["us"]) for n in sorted(related)]
    return result


def surface_writes(rows, end, by_frame, messages):
    """Bracket PLANE_SURF independently of the delayed latch and its DMA proof."""
    writes = windows = single_cpu = 0
    crossings = []
    for i, arm in enumerate(rows):
        if arm.done_ns >= end * 1000:
            break
        if arm.reg != PLANE_SURF:
            continue
        writes += 1
        if i < 2 or i + 2 >= len(rows):
            continue
        line, first, _, tail, last = rows[i-2:i+3]
        if (last.done_ns >= end * 1000 or
                (line.reg, first.reg, tail.reg, last.reg) != (PIPEDSL, FRMCOUNT, PIPEDSL, FRMCOUNT)):
            continue
        windows += 1
        cpus = [e.cpu for e in (line, first, arm, tail, last)]
        single_cpu += len(set(cpus)) == 1
        if first.value == last.value:
            continue
        # A different vCPU can enter the access before the previous one finishes.
        item = {
            "arm_seq": arm.seq, "cpus": cpus, "start": first.value, "end": last.value,
            "lines": [line.value, tail.value], "first_done_to_arm_ns": arm.before_ns - first.done_ns,
            "acquisition_ns": None if arm.owned else arm.acquired_ns - arm.before_ns,
            "inside_ns": arm.done_ns - arm.acquired_ns, "arm_done_to_last_ns": last.done_ns - arm.done_ns,
            "scan_phase": None, "console_line": None,
        }
        row = by_frame.get(last.value)
        if row and row["frame_before"] == first.value:
            # Scan timestamps are truncated to microseconds. Leave shared edges open.
            lo, hi = row["start_us"] * 1000, row["end_us"] * 1000 + 999
            if first.done_ns <= lo and hi < arm.before_ns:
                item["scan_phase"] = "before_write"
            elif arm.acquired_ns <= lo and hi < arm.done_ns:
                item["scan_phase"] = "inside_write"
        crossings.append(item)

    pairs = Counter((c["start"], c["end"]) for c in crossings)
    for item in crossings:
        pair = item["start"], item["end"]
        if pairs[pair] == 1 and item["scan_phase"] and messages is not None:
            item["console_line"] = messages.get(pair)
    return {"writes": writes, "consecutive": windows, "single_cpu": single_cpu,
            "console_checked": messages is not None, "crossings": crossings}


def bql_report(root, by_frame, samples, launch, end, messages=None):
    """Reject bad batches wholesale. A missing local anchor invalidates only its own association."""
    run = load(root / "run.json")
    if run["options"]["name"] != root.name:
        raise ValueError("Wrong BQL run identity")
    command = run["command"]
    expected = "-cost-mmio-" in command[0] or load(root / "experiment.json")["args"].get("scan_mmio") is True
    smp = command[command.index("-smp")+1]
    count = re.search(r"(?:^|,)maxcpus=(\d+)(?:,|$)", smp) or re.match(r"(?:cpus=)?(\d+)(?:,|$)", smp)
    if not count:
        raise ValueError("Missing vCPU count")
    with retention.reader(root / "qemu.log") as stream:
        rows = parse_bql(stream, launch, int(count[1]))
    if not rows:
        if expected:
            raise ValueError("Missing BQL probe output")
        return dict(status="not_recorded")
    by_reg, by_cpu = defaultdict(list), defaultdict(list)
    for e in rows:
        if e.done_ns < end*1000:
            by_reg[e.reg].append(e)
            by_cpu[e.cpu].append(e)
    issues = {}
    for sample in samples:
        frame = sample["frame"]
        try:
            sample["bql"] = bql_window(by_reg, by_cpu, by_frame[frame], sample)
        except ValueError as exc:
            issues[str(frame)] = str(exc)
    return dict(status="complete", profile_declared=expected, rows=len(rows),
                surface_writes=surface_writes(rows, end, by_frame, messages),
                by_cpu={k: len(v) for k, v in by_cpu.items()},
                outside_window=len(rows)-sum(map(len, by_cpu.values())), matched=len(samples)-len(issues),
                unmatched=issues)


def bql_group(samples):
    windows = [s["bql"] for s in samples if "bql" in s]
    overlaps = [e for w in windows for e in w["accesses"] if e["seq"] in w["overlap"]]
    counts = Counter(e["at_start"] for e in overlaps)
    return dict(matched=len(windows), triggered=sum(w["trigger"] is not None for w in windows),
                next_observed=sum(w["next_frmcount"] is not None for w in windows),
                next_is_frame=sum(w["next_is_frame"] is True for w in windows),
                current_history=sum(w["current_history"] for w in windows), accesses_at_start=counts,
                max_overlapping_acquisition_ns=max((e["acquisition_ns"] for e in overlaps if not e["owned"]),
                                                   default=None),
                max_overlapping_inside_ns=max((e["inside"]["wall_ns"] for e in overlaps), default=None))


def parse_cost(parts, line):
    if (len(parts) != len(FIELDS) or parts[0] not in ("timer", "read", "write", "enable")
            or any(not re.fullmatch(r"-?\d{1,19}", x) for x in parts[1:])):
        raise ValueError(f"Bad cost1 columns at qemu.log:{line}")
    row = dict(zip(FIELDS, [parts[0], *map(int, parts[1:])]))
    for key in FIELDS[1:]:
        value = row[key]
        if (key in OPTIONAL and value == -1) or (key == "late_ns" and value == -(1 << 63)):
            row[key] = None
        elif not (-(1 << 63) if key == "late_ns" else 0) <= value < 1 << 63:
            raise ValueError(f"Invalid {key} at qemu.log:{line}")
    start, span = row["start_us"], row["scan_us"]
    offset, duration = row["read_offset_us"], row["read_us"]
    write, length = row["write_offset_us"], row["write_us"]
    nested = sum(row[k] or 0 for k in ("dma_us", "verify_us", "snapshot_us"))
    recent = any(row[key] is not None and row[key] <= 12000 for key in ("line_age_us", "count_age_us"))
    reg = row["reg"]
    access = {"timer": reg == 0, "read": reg & 0xffc in (0, 0x40, 0x1ac),
              "write": reg & 0xfff == 0x19c, "enable": reg & 0xfff == 8}
    if (not access[row["source"]] or (row["source"] != "timer" and not 0x70000 <= reg < 0x73000)
            or (not reg and span < 500 and (row["late_ns"] or 0) < 125000 and not recent)
            or (duration is None and any(row[k] is not None for k in
                                         ("checkpoint_us", "dma_us", "verify_us", "snapshot_us")))
            or row["flip_pending"] > 1 or row["write_failed"] > 1
            or row["frame_before"] > row["frame"] or row["frame"] > row["due_frame"]
            or (offset is None) != (duration is None) or nested > (duration or 0)
            or (offset or 0) + (duration or 0) + (row["checkpoint_us"] or 0) > span
            or (write is None) != (length is None) or (row["write_failed"] and write is None)
            or (write is not None and (offset is None or write < offset or write+length > offset+duration
                                       or row["snapshot_us"] is None or length > row["snapshot_us"]))):
        raise ValueError(f"Inconsistent cost1 at qemu.log:{line}")
    if row["line_age_us"] is None:
        row["prev_line"] = row["line_frame"] = None
    if row["count_age_us"] is None:
        row["prev_count"] = None
    late = row["late_ns"]
    row.update(log_line=line, end_us=start + span, previous_call_visible=None,
               virtual_deadline_ns=None if late is None else row["virtual_start_ns"] - late)
    return row


def read_log(path):
    rows, scans, divisors = [], {}, set()
    headers = 0
    with path.open(errors="replace") as stream:
        for line, text in enumerate(stream, 1):
            if not text.startswith(("APL cost1", "APL scan ticks=", "LAB_CLOCK ")):
                continue
            if not text.endswith("\n"):
                raise ValueError(f"Truncated qemu.log:{line}")
            if text.startswith("APL cost1_fields "):
                if text.split()[2:] != FIELDS:
                    raise ValueError(f"Unknown cost1 schema at qemu.log:{line}")
                headers += 1
            elif text.startswith("APL cost1"):
                if not headers or not text.startswith("APL cost1 "):
                    raise ValueError(f"Missing cost1 schema at qemu.log:{line}")
                row = parse_cost(text.split()[2:], line)
                # The device updates period_us even for calls it does not print.
                period, gap, report = (row[k] for k in ("period_us", "between_us", "prev_report_us"))
                if (period is None) != (gap is None) or (period is None) != (report is None):
                    raise ValueError(f"Incomplete call history at qemu.log:{line}")
                if rows:
                    previous = rows[-1]
                    delta = row["start_us"] - previous["start_us"]
                    if delta < previous["scan_us"] or (period or 0) > delta:
                        raise ValueError(f"Overlapping scan calls at qemu.log:{line}")
                    if period is not None:
                        row["previous_call_visible"] = period == delta
                        if (gap + report > period or
                                (period == delta and period != previous["scan_us"] + gap + report)):
                            raise ValueError(f"Inconsistent period at qemu.log:{line}")
                rows.append(row)
            elif text.startswith("APL scan"):
                values = dict(re.findall(r"(\w+)=(\d+)\b", text))
                point = {k: int(values[k]) for k in COUNTERS}
                frame = point["ticks"] + point["missed"]
                if scans and frame <= next(reversed(scans)):
                    raise ValueError(f"Unordered checkpoint at qemu.log:{line}")
                scans[frame] = dict(log_line=line, **point)
            else:
                match = re.search(r"\bdivisor=(\d+)\b", text)
                if not match:
                    raise ValueError(f"Missing LAB_CLOCK divisor at qemu.log:{line}")
                divisors.add(int(match[1]))
    if headers and not rows:
        raise ValueError("Cost1 header without records")
    if len(divisors) > 1 or not divisors.issubset({1, 2, 4}):
        raise ValueError("Inconsistent LAB_CLOCK divisor")
    return rows, scans, headers, next(iter(divisors), None)


def console_events(path):
    events = []
    with path.open(errors="replace") as stream:
        for line, text in enumerate(stream, 1):
            atomic = "Atomic update failure" in text
            if not atomic and "vblank timeout" not in text:
                continue
            stamp = STAMP.search(text)
            when = int(stamp[1]) * 1000000 + int(stamp[2].ljust(6, "0")) if stamp else None
            previous = events[-1]["guest_us"] if events else None
            event = dict(console_line=line, kind="atomic" if atomic else "vblank_timeout",
                         guest_us=when, guest_interval_us=None, match="guest_only")
            if previous is not None and when is not None and when >= previous:
                event["guest_interval_us"] = when - previous
            if atomic:
                hit = ATOMIC.search(text)
                if hit:
                    event.update(pipe=hit[1], start=int(hit[2]), end=int(hit[3]),
                                 guest_duration_us=int(hit[4]))
                    lines = LINES.search(text)
                    if lines:
                        names = ("min", "max", "start", "end")
                        event["driver_lines"] = dict(zip(names, map(int, lines.groups())))
                else:
                    event["match"] = "unparsed"
            events.append(event)
    return events


def describe(rows):
    result = {}
    for key in ["scan_us", "virtual_delta_ns", "late_ns", *PHASES]:
        values = sorted(r[key] for r in rows if r[key] is not None)
        if values:
            result[key] = dict(n=len(values), median=median(values),
                               p95=values[(95*len(values)-1)//100], maximum=values[-1])
    return result


def load(path):
    with retention.reader(path) as stream:
        return json.load(stream)


def console_status(root, events, summary):
    """Absence of a parsed diagnostic needs evidence that the console was actually collected."""
    with retention.reader(root / "console") as stream:
        data = stream.read()
    if (not data or not data.endswith(b"\n") or summary.get("complete") is not True
            or any(e["match"] == "unparsed" for e in events)):
        return "missing, truncated or unparsed console"
    for word, kind, key in ((b"Atomic update failure", "atomic", "atomic_errors"),
                            (b"vblank timeout", "vblank_timeout", "vblank_timeout")):
        if data.count(word) != sum(e["kind"] == kind for e in events) or data.count(word) != summary.get(key):
            return "console counts disagree with rendering.json"
    return None


def presentations(path, launch, end):
    """Retain uniform startup latches for ordinal alignment. Only visible A1 requires a proof."""
    result, proofs = [], {}
    previous = None
    with retention.reader(path) as stream:
        for line, text in enumerate(stream, 1):
            if not text.startswith((b"APL present ", b"APL proof ")):
                continue
            row = scanout._fields(text)
            tick, frame = key = tuple(scanout.number(row, k) for k in (b"tick", b"frame"))
            if text.startswith(b"APL proof "):
                if key in proofs:
                    raise ValueError(f"Duplicate DMA proof at qemu.log:{line}")
                proofs[key] = row
                continue
            stamp = scanout.number(row, b"us")
            latch = scanout.number(row, b"latch")
            visible = scanout.number(row, b"different") > 0
            if (not text.endswith(b"\n") or latch != len(result) + 1 or stamp < launch
                    or result and (stamp <= result[-1]["us"] or frame <= result[-1]["frame"])):
                raise ValueError(f"Discontinuous A1 record at qemu.log:{line}")
            proof = proofs.pop(key, None)
            if visible:
                scanout._check(row, proof, previous)
                previous = row
            elif proof or previous:
                raise ValueError(f"Unexpected uniform latch at qemu.log:{line}")
            result.append(dict(frame=frame, tick=tick, latch=latch, us=stamp, present_line=line,
                               live=int(row[b"live"], 16) if visible else None,
                               crc32=proof[b"scan"].decode() if visible else None))
    if proofs:
        raise ValueError("Unpaired DMA proof")
    return [p for p in result if p["us"] <= end]


def requests(root, by_frame):
    """A missing request archive cannot turn a missing write into a no-request control."""
    recording = load(root / "recording.json")
    meta = recording["scan_requests"]
    with retention.reader(root / "scan-requests.json") as stream:
        data = stream.read()
    report = json.loads(data)
    attempts = report["attempts"]
    if (meta["file"] != "scan-requests.json" or meta["sha256"] != sha256(data).hexdigest()
            or report["version"] != 1 or report["run"] != root.name or report["clock"] != "CLOCK_MONOTONIC"
            or report["scan_poll_ms"] != recording["scan_poll_ms"] or len(attempts) != meta["attempts"]
            or report["summary"]["outcomes"] != Counter(a["outcome"] for a in attempts)):
        raise ValueError("Invalid request archive identity or digest")
    result, late = {}, {}
    ends: list[int] = []
    for i, a in enumerate(attempts):
        frame = a["frame"]
        earliest = a.get("reserved_us", a["start_us"])
        if (not (a["start_us"] <= earliest <= a["ready_us"] <= a["end_us"]) or frame in result
                or (ends and a["start_us"] < ends[-1]) or a["bytes_observed"] != 5529608):
            raise ValueError(f"Incomplete or ambiguous scan request {i}")
        row = by_frame.get(frame)
        item = {"index": i, "start_us": a["start_us"], "ready_us": a["ready_us"], "outcome": a["outcome"]}
        if row and row["write_us"] is not None:
            start = row["start_us"] + row["write_offset_us"]
            if not earliest <= start <= a["ready_us"] or row["write_us"] < 0:
                raise ValueError(f"Write outside request {i}")
            # fstat can see the full size before the writer samples its clock after write().
            # Leave this interval unknown without discarding unrelated, ordered requests.
            lag = start + row["write_us"] - a["ready_us"]
            if lag > 0:
                if (row["write_failed"] or a["outcome"] != "published" or a["after_frame"] != frame
                        or not a["ready_us"] <= a["snapshot_us"] <= a["published_us"] <= a["end_us"]):
                    raise ValueError(f"Unconfirmed late writer timestamp at request {i}")
                item["writer_stamp_after_ready_us"] = lag
                late[frame] = a["published_us"], a["different"]
        result[frame] = item
        ends.append(a["end_us"])
    if late:
        published = [(p["frame"], p["host_us"], p["different"]) for p in load(root / "published.json")
                     if p["frame"] in late and p["category"] == "HYBRID" and p["plane"] == "A1"]
        if published != [(frame, *stamp) for frame, stamp in late.items()]:
            raise ValueError("Missing or ambiguous A1 confirmation for a late writer timestamp")
    if any(row["write_us"] is not None and frame not in result for frame, row in by_frame.items()):
        raise ValueError("Unrecorded scan request")
    return result, [a["start_us"] for a in attempts], [a["ready_us"] for a in attempts]


def request_state(row, archive):
    if archive is None:
        return "unknown", None
    attempts, starts, ready = archive
    attempt = attempts.get(row["frame"])
    if attempt:
        ok = (row["write_us"] is not None and not row["write_failed"]
              and "writer_stamp_after_ready_us" not in attempt)
        return ("requested" if ok else "unknown"), attempt
    i = bisect_left(ready, row["start_us"])
    if row["write_us"] is not None or (i < len(ready) and starts[i] <= row["end_us"]):
        return "unknown", None
    return "no_request", None


def driver_trace(root, presents, launch, end, summary):
    """Reconstruct only a complete ordinal stream. A CPU ID is not a caller ID."""
    retention.check_run(root)
    if load(root / "run.json")["options"]["name"] != root.name:
        raise ValueError("Wrong lifecycle identity")
    sites = [s["label"] for s in load(root / "sites.json")]
    totals = load(root / "totals.json")
    drm, timers, planes, marks, sums = {}, {}, {}, [], {}
    names = {"drm.atomic.result": drm, "anim.timer": timers, "drm.plane": planes}
    with retention.reader(root / "lifecycle.trace") as stream:
        origin = int(stream.readline().split()[1])
        p = []
        for line, text in enumerate(stream, 2):
            p = text.split()
            if p[0] == b"sum":
                if int(p[1]) in sums:
                    raise ValueError(f"Duplicate summary at lifecycle.trace:{line}")
                sums[int(p[1])] = tuple(map(int, p[2:]))
            if p[0] not in (b"pc", b"rd", b"wr"):
                continue
            name, when = sites[int(p[1])], int(p[2])
            point = (when, line, name)
            if origin <= when <= end:
                marks.append(point)
            if name in names:
                n = int(p[4])
                if p[0] != b"pc" or n in names[name] or not origin <= when <= end:
                    raise ValueError(f"Ambiguous {name} at lifecycle.trace:{line}")
                names[name][n] = point
                if name == "drm.atomic.result" and p[5:] != [b"0"]:
                    raise ValueError(f"Nonzero or unreadable DRM result at lifecycle.trace:{line}")
    if not p or p[0] != b"end" or not launch <= origin < end <= int(p[1]):
        raise ValueError("Inconsistent lifecycle interval")
    for name, records in (("drm.atomic.result", drm), ("anim.timer", timers)):
        total = totals[name]
        count, last, translations, mismatches = sums[sites.index(name)]
        if (not records or sites.count(name) != 1 or sorted(records) != list(range(1, count + 1))
                or count != total["count"] or not translations or translations != total["translations"]
                or mismatches or total["mismatches"] or last != records[count][0] or last-origin != total["last_us"]
                or any(records[i][0] >= records[i+1][0] for i in range(1, count))):
            raise ValueError(f"Missing, mismatched or unordered {name} samples")
    verified = sum(p["crc32"] is not None for p in presents)
    if (len(drm) + 2 != len(presents) or len(timers) != len(drm) + 1 or summary.get("complete") is not True
            or summary["clock"] != "CLOCK_MONOTONIC" or summary["last_latch"]["latch"] != len(presents)
            or not summary["dma_crc_ok"] == summary["dma_crc_total"] == verified
            or any(p["crc32"] is not None for p in presents[:2])
            or summary["drm_total"] != len(drm) or summary["drm_sampled"] != len(drm)
            or summary["last_latch"]["us"] != presents[-1]["us"] - origin):
        raise ValueError("Incomplete DRM or latch window")
    # Ties at microsecond precision retain trace order, without inferring CPU order.
    marks.sort()
    result = {}
    for n, (prior, present) in enumerate(zip(presents[1:], presents[2:]), 1):
        stamp, line, _ = drm[n]
        timer, timer_line, _ = timers[n+1]
        i, j = bisect_left(marks, drm[n]), bisect_left(marks, timers[n+1])
        if i == 0 or i + 1 == len(marks) or j + 1 == len(marks):
            raise ValueError("Incomplete DRM neighbourhood")
        result[present["frame"]] = dict(
            n=n, line=line, return_us=stamp, return_minus_present_us=stamp-present["us"],
            between_latches=prior["us"] < stamp < present["us"],
            plane_to_return_us=stamp-planes[n][0] if n in planes and prior["us"] < planes[n][0] < stamp else None,
            previous=marks[i-1][2], gap_before_us=stamp-marks[i-1][0],
            following=marks[i+1][2], gap_after_us=marks[i+1][0]-stamp,
            anim_timer_line=timer_line, timer_minus_return_us=timer-stamp,
            after_timer=marks[j+1][2], gap_after_timer_us=marks[j+1][0]-timer)
    return result


def neighbour(present, row, scans, archive, driver, message):
    frame = present["frame"]
    prev, now = scans.get(row["frame_before"]), scans.get(frame)
    if (not prev or not now or row["frame_before"] + 1 != frame or not row["flip_pending"]
            or not row["start_us"] <= present["us"] <= row["end_us"]
            or not present["present_line"] < now["log_line"] < row["log_line"]
            or now["ticks"] != present["tick"] or now["latches"] != present["latch"]
            or any(now[k] != prev[k]+1 for k in ("ticks", "arms", "latches"))):
        raise ValueError(f"Unverified scan and latch association at frame {frame}")
    line, count, arm = (row[k+"_age_us"] for k in ("line", "count", "arm"))
    valid = (None not in (line, count, arm, row["period_us"]) and row["prev_count"] == row["line_frame"] == frame-1
             and max(line, count, arm) < row["period_us"])
    coverage, attempt = request_state(row, archive)
    if driver:
        driver = dict(driver, return_minus_start_us=driver["return_us"]-row["start_us"],
                      return_minus_end_us=driver["return_us"]-row["end_us"])
    timing = {k: row[k] for k in ("log_line", "source", "reg", "start_us", "scan_us", "cpu_us", "late_ns",
                                  "read_offset_us", "read_us", "dma_us", "verify_us", "snapshot_us",
                                  "write_offset_us", "write_us", "arm_age_us", "line_age_us", "count_age_us",
                                  "prev_line", "line_frame", "prev_count")}
    phases = [row[k] for k in ("dma_us", "verify_us", "snapshot_us")]
    timing["read_other_us"] = None if None in phases else row["read_us"]-sum(phases)
    return dict(**present, **timing, atomic_message=message, request=coverage, attempt=attempt, drm=driver,
                arm_to_pipedsl_us=arm-line if valid else None, arm_to_frmcount_us=arm-count if valid else None,
                pipedsl_to_frmcount_us=line-count if valid else None)


def c43_delays(path, scans):
    """Report observed same-sequence CSI waits only. Missing CSI is not a negative control."""
    checkpoints = {row["log_line"]: f for f, row in scans.items()}
    active, pairs, previous, paired = {}, defaultdict(list), None, 0
    with retention.reader(path) as stream:
        for i, line in enumerate(stream, 1):
            if i in checkpoints:
                previous = checkpoints[i]
            elif line.startswith((b"APL CSI ack ", b"APL CSI is_ack ")):
                fields = dict(re.findall(rb"(host_us|seq)=(\d+)\b", line))
                seq, when = int(fields[b"seq"]), int(fields[b"host_us"])
                if line.startswith(b"APL CSI ack "):
                    if seq in active:
                        raise ValueError(f"Ambiguous CSI ack at qemu.log:{i}")
                    active[seq] = when
                    continue
                start = active.pop(seq, None)
                if start is None or when < start:
                    raise ValueError(f"Unpaired CSI is_ack at qemu.log:{i}")
                paired += 1
                if previous is not None and when-start >= 150000:
                    pairs[previous+2].append((seq, i, when, when-start))
    if not paired:
        raise ValueError("Missing CSI acknowledgement pairs")
    return pairs


def c43_matches(path, scans, samples):
    delays = c43_delays(path, scans)
    matches = []
    for item in samples:
        frame, latch, driver = item["frame"], item["latch"], item["drm"]
        if (not driver or driver["return_minus_present_us"] > -40000
                or any(scans.get(f, {}).get(k) != latch-1
                       for f in (frame-2, frame-1) for k in ("arms", "latches"))):
            continue
        for seq, line, end, delay in delays.get(frame, ()):
            gap = driver["return_us"]-end
            if 0 <= gap <= 12000:
                matches.append(dict(frame=frame, seq=seq, is_ack_line=line, wait_us=delay,
                                    is_ack_to_return_us=gap, return_to_present_us=-driver["return_minus_present_us"]))
    return matches


def group(samples):
    ranges = {}
    for key in ("arm_to_pipedsl_us", "arm_to_frmcount_us", "pipedsl_to_frmcount_us", "scan_us", "write_us",
                "return_minus_start_us", "return_minus_end_us", "return_minus_present_us", "gap_before_us", "gap_after_us",
                "timer_minus_return_us", "gap_after_timer_us"):
        values = [(s.get(key, (s["drm"] or {}).get(key)), s["frame"]) for s in samples]
        values = [(value, frame) for value, frame in values if value is not None]
        if values:
            ranges[key] = dict(n=len(values), minimum=min(values)[0], minimum_frame=min(values)[1],
                               maximum=max(values)[0], maximum_frame=max(values)[1])
    return dict(n=len(samples), ranges=ranges,
                arm_line_count=sum(s["arm_to_pipedsl_us"] is not None and s["arm_to_pipedsl_us"] > 0
                                   and s["pipedsl_to_frmcount_us"] > 0 for s in samples),
                returns_after_present=sum(bool(s["drm"] and s["drm"]["return_minus_present_us"] > 0)
                                          for s in samples))


def visible(root, by_frame, scans, launch, end, summary, events, console_issue, requested, include_all):
    report = dict(issues=[], groups={}, frames=[], c43_matches=None)
    if console_issue:
        report["issues"].append(f"Unknown negative controls: {console_issue}")
    if not by_frame or launch is None:
        report["bql"] = dict(status="no_window")
        report["issues"].append("No single C44 epoch with observation boundaries")
        return report
    presents = presentations(root / "qemu.log", launch, end)
    archive = None
    driver = {}
    try:
        archive = requests(root, by_frame)
        late = [{"frame": f, **a} for f, a in archive[0].items() if "writer_stamp_after_ready_us" in a]
        if late:
            report["late_writer_timestamps"] = late
    except EVIDENCE_ERRORS as exc:
        report["issues"].append(f"Unknown requests: {exc}")
    try:
        driver = driver_trace(root, presents, launch, end, summary)
    except EVIDENCE_ERRORS as exc:
        report["issues"].append(f"Unknown DRM alignment: {exc}")
    messages = {e["end"] for e in events if e["match"] == "exact_counter_pair"}
    groups, samples = defaultdict(list), []
    for p in presents:
        if p["crc32"] is None:
            continue
        frame = p["frame"]
        row = by_frame.get(frame)
        if not row or row["end_us"] > end:
            report["issues"].append(f"No complete cost record for visible frame {frame}")
            continue
        message = True if frame in messages else (None if console_issue else False)
        item = neighbour(p, row, scans, archive, driver.get(frame), message)
        samples.append(item)
        category = {True: "atomic", False: "no_atomic_message", None: "unknown"}[message]
        groups[category].append(item)
        groups[category + "_" + item["request"]].append(item)
    if driver:
        try:
            report["c43_matches"] = c43_matches(root / "qemu.log", scans, samples)
        except EVIDENCE_ERRORS as exc:
            report["issues"].append(f"Unknown C43 comparison: {exc}")
    for item in groups.get("atomic", []):
        item["controls_at_least_as_long"] = None if console_issue else Counter(
            s["request"] for s in groups.get("no_atomic_message", []) if s["scan_us"] >= item["scan_us"])
    try:
        lines = None if console_issue else {(e["start"], e["end"]): e["console_line"]
                                           for e in events if e["match"] == "exact_counter_pair"}
        report["bql"] = bql_report(root, by_frame, samples, launch, end, lines)
    except EVIDENCE_ERRORS as exc:
        report["bql"] = dict(status="rejected", reason=str(exc))
        report["issues"].append(f"Unknown BQL timing: {exc}")
    report.update(verified=len(samples), visible_dma=sum(p["crc32"] is not None for p in presents),
                  groups={name: group(items) for name, items in groups.items()},
                  frames=[s for s in samples if include_all or s["atomic_message"] or s["frame"] in requested])
    if report["bql"]["status"] == "complete":
        for name, items in groups.items():
            report["groups"][name]["bql"] = bql_group(items)
    return report


def analyze(root, frames=(), include_all=False):
    rows, scans, headers, divisor = read_log(root / "qemu.log")
    console = root / "console"
    events = console_events(console) if console.is_file() else []
    launch = end = None
    if (root / "host.json").is_file():
        marks = json.loads((root / "host.json").read_bytes())
        starts = [r[0] for r in marks if r[1] == "qemu.launch"]
        stops = [r[0] for r in marks if r[1] == "observation.end"]
        if len(starts) == len(stops) == 1:
            launch, end = starts[0], stops[0]
        if launch is not None and (end <= launch or rows and not launch <= rows[0]["start_us"] <= end):
            raise ValueError("Cost records outside the closed launch")

    # Each pipe A re-enable clears the history and emits a fresh header.
    # A guest counter alone cannot disambiguate two epochs.
    by_frame = {}
    if headers == 1:
        for row in rows:
            frame = row["frame"]
            if frame != row["frame_before"]:
                if by_frame and row["frame_before"] < next(reversed(by_frame)):
                    raise ValueError("Overlapping scan transitions")
                by_frame[frame] = row

    def detail(frame):
        row = by_frame.get(frame)
        if not row:
            return None
        before = row["frame_before"]
        prev, point = scans.get(before), scans.get(frame)
        if point and point["log_line"] >= row["log_line"]:
            raise ValueError(f"Checkpoint after cost1 for frame {frame}")
        delta = None
        if prev and point and point["ticks"] == prev["ticks"] + 1:
            delta = {k: point[k]-prev[k] for k in COUNTERS}
        late = row["late_ns"]
        return dict(**row, since_launch_us=None if launch is None else row["start_us"] - launch,
                    nominal_host_late_us=late * divisor / 1000 if divisor and late is not None else None,
                    within_observation=None if end is None else row["end_us"] <= end,
                    checkpoint=point, checkpoint_delta=delta)

    pairs = Counter((e["start"], e["end"]) for e in events if e.get("pipe") == "A")
    for event in events:
        if event.get("pipe") != "A":
            continue
        a, b = event["start"], event["end"]
        if divisor:
            event["nominal_host_duration_us"] = event["guest_duration_us"] * divisor
        if headers > 1 or pairs[a, b] != 1:
            event["match"] = "ambiguous"
        elif b not in by_frame or by_frame[b]["frame_before"] != a:
            event["match"] = "unobserved"
        else:
            after = by_frame.get(b+1)
            event.update(match="exact_counter_pair", previous=detail(a), crossing=detail(b),
                         following=detail(b+1) if after and after["frame_before"] == b else None)

    summary = {}
    try:
        summary = load(root / "rendering.json")
        console_issue = console_status(root, events, summary)
    except EVIDENCE_ERRORS as exc:
        console_issue = str(exc)
    if launch is None or headers != 1 or any(e["kind"] == "atomic" and e["match"] != "exact_counter_pair"
                                              for e in events):
        console_issue = console_issue or "Incomplete observation or ambiguous atomic counter"
    usable = console_issue is None
    controls = [r for f, r in by_frame.items() if usable and (end is None or r["end_us"] <= end)
                and not any(a < f and b > r["frame_before"] for a, b in pairs)]
    largest = sorted(controls, key=lambda r: r["scan_us"], reverse=True)[:3]
    return dict(run=root.name, schema="APL cost1", headers=headers, divisor=divisor,
                rows=len(rows), sources=Counter(r["source"] for r in rows),
                checkpoints=len(scans), matched_checkpoints=len(scans.keys() & by_frame.keys()),
                past_end=None if end is None else sum(r["end_us"] > end for r in rows),
                unreported_predecessors=sum(r["previous_call_visible"] is False for r in rows),
                timing_selection={"min_scan_us": 500, "min_late_ns": 125000, "recent_mmio_us": 12000,
                                  "all_mmio_catchups": True},
                not_sampled=len(scans.keys() - by_frame.keys()) if headers <= 1 else None,
                sampled=describe(rows), events=events, console_issue=console_issue,
                visible=visible(root, by_frame, scans, launch, end, summary, events, console_issue, frames, include_all),
                no_atomic_message=dict(usable=usable and headers == 1, n=len(controls),
                                       sampled=describe(controls),
                                       largest_frames=[r["frame"] for r in largest]),
                requested={str(f): detail(f) for f in frames},
                limits=["Selected calls only. Missing rows do not imply zero cost or a short scan.",
                        "Guest intervals span console diagnostics only. Vblank timeouts have no host anchor.",
                        "Durations in us are host values except guest_* fields. Cost1 durations in ns are virtual.",
                        "Read includes DMA, verification and snapshot. Snapshot includes the write.",
                        "A counter match does not date the driver operation. due_frame is a prediction.",
                        "A missing atomic message does not establish a successful display update.",
                        "Cost1 retains the last completed 32-bit pipe A reads only. The guest caller is unknown.",
                        "BQL seq follows lock order. A vCPU index identifies neither a guest thread nor a caller.",
                        "A complete BQL batch does not guarantee per-frame matches. Check unmatched and next_is_frame.",
                        "BQL ns use host monotonic, thread CPU or virtual clocks separately. Edge means sub-us ambiguity.",
                        "Pre-access includes acquisition overhead. Already owned means no new lock wait was measured.",
                        "Wall minus thread CPU includes sampling skew and possible off-CPU time, not its cause.",
                        "Only accesses completed before observation.end are matched. Overlap does not imply causation.",
                        "A signed X_to_Y_us is Y minus X. Absolute times use host CLOCK_MONOTONIC.",
                        "Return n is compared by order with latch n+2 and anim.timer n+1, not by transaction ID.",
                        "Lifecycle gaps cover emitted pc, rd and wr samples only, not a CPU stall.",
                        "Tied timestamps retain trace order. Sparse drm.plane samples are never interpolated.",
                        "C43 matches are retrospective CSI timing coincidences, not an error classifier.",
                        "No request means no open start-to-ready interval during the scan in a checked archive."])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("run", help="Closed Linux run ID or directory")
    parser.add_argument("--frame", action="append", type=int, default=[], help="Additional pipe A frame")
    parser.add_argument("--all-visible", action="store_true", help="List every verified A1 neighbourhood")
    args = parser.parse_args()
    try:
        path = RUNS / args.run if re.fullmatch(r"L[0-9]{3,5}", args.run) else Path(args.run)
        print(json.dumps(analyze(path, args.frame, args.all_visible), indent=2, allow_nan=False))
    except EVIDENCE_ERRORS as error:
        parser.error(str(error))
