"""Diagnose BC/Audio selections in one closed Linux run, without contacting the bench.

Times are host CLOCK_MONOTONIC microseconds relative to lifecycle.trace's origin.
Animation steps are guest milliseconds. A missing probe is null, an observed
empty window is []. DisplayStatus observations include partial UART captures.
Only sync.py can credit a transaction. A changed A1 does not identify its content.
Each selection ends at the next insert, connection change or observation end.
first_pair_us dates the first fresh pair, even if a side retained its prior
context. stable_pair requires two reports per side, no regression and no
four-second gap from each side's first target report to the end of the window.
An exit status of zero means the report was computed, not that a switch passed.

With --first-audio, delay_us is relative to the first Audio insert. Guest
elapsed_ms comes only from anim.step. This report does not inspect A1 pixels.
"""
import argparse
from collections import defaultdict
import json
from pathlib import Path
import struct
import sys

if __package__:
    from . import retention, sync, video_audit
else:
    import retention, sync, video_audit

# Use the offline decoder without loading the interactive WebSocket adapter.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
try:
    import mmi_j285_lab as k28
except ModuleNotFoundError as error:
    if error.name != "mmi_j285_lab":
        raise
    k28 = None
finally:
    sys.path.pop(0)


TARGET = {32: ("Audio", 4, 32, 8), 176: ("BC", 1, 177, 1)}
PROBES = {
    "sync.configured": "rax", "sync.display": "rsi", "sync.focus": "r12",
    "fade.tab.start": "rdi", "anim.step": "rdx", "fade.sample": "value",
    "fade.window": "rdx", "fade.mode.dest": "value", "fade.tab.dest": "value",
    "cluster.context": "rsi", "alive.failed": None,
}


def load(directory, name):
    return json.loads((directory / (name + ".json")).read_bytes())


def recording(directory):
    retention.check_run(directory)
    if load(directory, "experiment")["args"]["name"] != directory.name:
        raise ValueError("Directory and experiment disagree")
    if k28 is None:
        raise RuntimeError("The full report requires the K28 decoder mmi_j285_lab")
    origin, raw, totals = k28.decode(directory / "lifecycle.trace", load(directory, "sites"))
    events = defaultdict(list)
    for row in raw:
        if row["name"] in PROBES:
            events[row["name"]].append(row)
    del raw
    coverage = {}
    for name, key in PROBES.items():
        rows, total = events[name], totals.get(name)
        if not total:
            status = "not_instrumented"
        elif (total["mismatches"] or total["count"] != len(rows)
              or any(r["n"] != i or (key and r.get(key) is None) for i, r in enumerate(rows, 1))):
            status = "incomplete"
        else:
            status = "observed" if rows else "no_hits"
        coverage[name] = dict(status=status, hits=len(rows))
    for row in retention.timeline(directory):
        if row["name"] in ("observation.end", "vehicle.request", "gpu.present", "gpu.proof", "csi.dma", "csi.start"):
            events[row["name"]].append(row)
    stop, = [t for t, name in load(directory, "host") if name == "observation.end"]
    end, = [r["us"] for r in events["observation.end"]]
    with (directory / "lifecycle.trace").open("rb") as stream:
        stream.seek(max(0, stream.seek(0, 2) - 128))
        finish = int(stream.read().splitlines()[-1].split()[1])
    if not 0 < end == stop - origin <= finish - origin:
        raise ValueError("Observation and lifecycle clocks disagree")
    for name in events:
        events[name] = [r for r in events[name] if 0 <= r["us"] <= end]
    return origin, end, events, coverage


def serial(directory, origin):
    """Keep raw status observations distinct from the strict ACK/session checks."""
    streams = {s: sync.Stream(directory / f, i) for s, (f, i) in sync.SIDES.items()}
    acks = {s: streams[s].peer_acks(streams[peer]) for s, peer in (("P3853", "J285"), ("J285", "P3853"))}
    timing = {}
    bridge = sync.bridge_report(directory, streams, timeline=timing)
    samples, observations = sync.sample_report(directory / "fpk-samples.jsonl", streams, acks, timeline=timing)
    transactions = sync.menu_events(streams, acks, timing)
    rudi, changes = sync.context_report(directory / "rudi-browser.jsonl", observations, events=transactions)
    states = defaultdict(list)
    if timing:
        for side, stream in streams.items():
            for msg in stream.displays:
                first, stamp, line = sync.message_span(stream, msg, timing)
                states[side].append(dict(first_us=first - origin, us=stamp - origin, line=line,
                                         **msg.display(), sync=msg.sync, admitted=msg.admitted,
                                         generation=msg.generation))
    report = dict(bridge=bridge["status"], timed=bool(timing), samples=samples["status"],
                  errors={s: dict(v.errors) for s, v in streams.items()})
    return states, rudi["requests"], {r["request_us"] for r in changes}, report


def pair_at(latest, stamp):
    if all(r and r["sync"] and r["admitted"] and 0 <= stamp - r["first_us"] < sync.STATUS_US
           for r in latest.values()):
        return sync.paired_context({s: {"display": r} for s, r in latest.items()})


def first_pair(states, start, stop, target):
    """Require a new DisplayStatus on both sides, even if a cached one matches."""
    latest = dict.fromkeys(sync.SIDES)
    reports = [(row["line"], side, row) for side in sync.SIDES for row in states[side]
               if start < row["first_us"] and row["us"] < stop]
    for _, side, row in sorted(reports, key=lambda entry: entry[0]):
        latest[side] = row
        if pair_at(latest, row["us"]) == target:
            return row["us"]


def display(rows, start, stop, context, focus):
    """A stable target needs repeated fresh reports through the end of this window."""
    def hit(r):
        return (r["sync"] and r["admitted"] and r["state"] == 3
                and r["context"] == context and r["focus"] == focus)

    before = next((r for r in reversed(rows) if r["us"] < start), None)
    inside = [r for r in rows if start < r["first_us"] and r["us"] < stop]
    index = next((i for i, r in enumerate(inside) if hit(r)), None)
    tail = inside[index:] if index is not None else []
    gaps = [b["us"] - a["first_us"] for a, b in zip(tail, tail[1:])]
    if tail:
        gaps.append(stop - tail[-1]["first_us"])
    stable = (len(tail) >= 2 and max(gaps) < sync.STATUS_US and
              all(hit(r) and r["generation"] == tail[0]["generation"] for r in tail))
    return dict(before=before, reports=len(inside), first_target=tail[0] if tail else None,
                last=inside[-1] if inside else None, target_reports=sum(map(hit, inside)),
                max_gap_after_target_us=max(gaps, default=None), stable_to_end=stable if inside else None)


def animation(events, coverage, start, stop, target):
    def values(name):
        if coverage[name]["status"] in ("not_instrumented", "incomplete"):
            return None
        key = PROBES[name]
        result = []
        for e in events[name]:
            if start < e["us"] < stop:
                value = e[key] if key else None
                if name == "fade.sample":
                    value, = struct.unpack("<f", struct.pack("<I", value))
                result.append(dict(us=e["us"], value=value))
        return result

    probes = {name: values(name) for name in PROBES if name != "anim.step"}
    starts, windows = probes["fade.tab.start"], probes["fade.window"]
    steps = None
    if starts is not None and windows is not None and len(starts) <= 1:
        steps = values("anim.step")
        if steps is not None:
            steps = [e for e in steps if starts and windows and starts[0]["us"] < e["us"] < windows[-1]["us"]]
            elapsed = 0
            for step in steps:
                step["delta_ms"] = step.pop("value")
                elapsed += step["delta_ms"]
                step["elapsed_ms"] = elapsed
    probes["anim.step"] = steps
    menu, mode, cluster, focus = TARGET[target]
    expected = {"sync.display": target, "fade.tab.start": None, "fade.window": 1,
                "fade.mode.dest": mode, "cluster.context": cluster}
    stage = "context_written"
    previous = start
    for name, value in expected.items():
        rows = probes[name]
        if rows is None:
            stage = "unverified:" + name
        elif name in ("sync.display", "fade.tab.start") and len(rows) > 1:
            stage = "ambiguous:" + name
        elif not rows:
            stage = "missing:" + name
        else:
            match = next((r["us"] for r in rows if value is None or r["value"] == value), None)
            if match is None:
                stage = "window_skipped" if name == "fade.window" else "unexpected:" + name
            elif match <= previous:
                stage = "unordered:" + name
            else:
                previous = match
                continue
        break

    def last_write(name, until):
        if probes[name] is not None:
            return next((e[PROBES[name]] for e in reversed(events[name]) if e["us"] < until), None)

    return dict(menu=menu, expected=dict(mode=mode, J285=cluster, P3853=target, focus=focus),
                stage=stage, probes=probes, mode_before=last_write("fade.mode.dest", start),
                mode_last=last_write("fade.mode.dest", stop), context_before=last_write("cluster.context", start),
                context_last=last_write("cluster.context", stop))


def visual(frames, reference, before, start, stop, tab, target):
    if not before:
        return None
    after = max(start, tab or start)
    window = [f for f in frames if after < f["us"] and f["published_us"] < stop]
    if not window:
        return None
    out = dict(before=before, first=None, comparison=None,
               changed=any(f["sha256"] != before["sha256"] for f in window),
               distinct_latches=len({f["latch"] for f in window}))
    if reference:
        base = reference["sha256"]
        home = target == 176
        if (before["sha256"] == base) != home:
            out["comparison"] = "restored" if home else "different"
            out["first"] = next((f for f in window if (f["sha256"] == base) == home), None)
    return out


def controls(directory, reference, published, verified, rasters):
    """Only snapshots with a corroborated latch and original bytes can be compared."""
    if not reference:
        return []
    base = memoryview(video_audit.pixels_for(rasters, reference["sha256"])).cast("I")
    publications = {f["frame"]: f for f in published}
    result = []
    for path in sorted((directory / "controls").glob("*.json")):
        meta = json.loads(path.read_bytes()).get("meta") or {}
        frame = verified.get(meta.get("frame"))
        if not frame or any(meta.get(k) != publications[meta["frame"]][k]
                            for k in ("category", "plane", "sha256", "monotonic_us")):
            continue
        data = memoryview(video_audit.pixels_for(rasters, frame["sha256"])).cast("I")
        result.append(dict(control=path.stem, latch=frame["latch"], us=frame["us"], published_us=frame["published_us"],
                           different_pixels=sum(a != b for a, b in zip(base, data, strict=True))))
    return result


def browser_session(directory, *, allow_empty=False):
    browser = load(directory, "browser")
    rows, status = sync.read_rows(directory / "rudi-browser.jsonl")
    valid_log = status == "ok" or (allow_empty and status in ("empty", "missing"))
    if (not valid_log or browser["running"] is not False or browser["run"] != directory.name
            or not browser["instance"] or browser["source"] != "P3853 BrowserFpk"
            or any(r.get("instance") != browser["instance"] or r.get("run") != directory.name
                   or not browser["started_us"] <= r["host_us"] <= browser["stopped_us"] for r in rows)):
        raise ValueError("Missing or mixed BrowserFpk session")
    return browser, rows


def analyze(directory: Path):
    origin, end, events, coverage = recording(directory)
    browser, rows = browser_session(directory)
    states, requests, confirmed, transport = serial(directory, origin)
    if not any(r.get("context") in TARGET for r in requests) or any(
            r["outcome"] in ("invalid_request", "ambiguous_session")
            or not origin < r["host_us"] < origin + end for r in requests):
        raise ValueError("No unambiguous in-run selections")
    issues = [f"Missing {name}" for name in ("qemu.log", "published.json", "planes.json")
              if not (directory / name).is_file()]
    published, verified, rasters = [], {}, {}
    if not issues:
        video_audit.corroborate(directory, events, origin, end)
        published = load(directory, "published")
        _, verified, rasters = video_audit.scanout(directory, events, published,
                                                  load(directory, "planes"), origin, end, issues)
    frames = list(verified.values())
    reference = None
    snapshots = []
    results = []
    for i, request in enumerate(requests):
        target = request["context"]
        if target not in TARGET:
            continue
        stamp = request["host_us"]
        start = stamp - origin
        stop = min(end, browser["stopped_us"] - origin,
                   requests[i + 1]["host_us"] - origin if i + 1 < len(requests) else end,
                   next((r["host_us"] - origin for r in rows if r["host_us"] > stamp
                         and r.get("connection") != request["connection"]), end))
        result = animation(events, coverage, start, stop, target)
        expected, probes = result["expected"], result["probes"]
        uart = request.get("uart", {})
        result.update(start_us=start, stop_us=stop, connection=request["connection"], session=request["sessionId"],
                      response_session=uart.get("rudi_session_id"), uart=uart.get("status"), rudi=request["outcome"],
                      uart_delay_us=uart.get("response_delay_us"), confirmed_by_sync=stamp in confirmed)
        sides = {s: display(states[s], start, stop, expected[s], expected["focus"]) for s in sync.SIDES}
        initial = pair_at({s: side["before"] for s, side in sides.items()}, start)
        first = first_pair(states, start, stop, target)
        stable = None
        if all(s["reports"] for s in sides.values()):
            stable = first is not None and all(s["stable_to_end"] for s in sides.values())
        failures = probes["alive.failed"]
        result.update(displays=sides, initial_pair=initial, first_pair_us=first, stable_pair=stable,
                      changed_pair=initial != target if first is not None and initial is not None else None,
                      failures_before_pair_us=[r["us"] for r in failures if first is None or r["us"] < first]
                      if failures is not None else None)
        lower = max(start - video_audit.AGE, browser["started_us"] - origin,
                    requests[i - 1]["host_us"] - origin if i else 0)
        before = next((f for f in reversed(frames) if lower < f["us"] and f["published_us"] < start), None)
        if i == 0 and initial == 176:
            reference = before
            snapshots = controls(directory, reference, published, verified, rasters)
        tab = next((e["us"] for e in probes["fade.tab.dest"] or [] if e["value"] == expected["mode"]), None)
        cutoff = min((e["us"] for e in events["vehicle.request"] if start < e["us"] < stop), default=stop)
        picture = visual(frames, reference, before, start, cutoff, tab, target)
        if picture and reference:
            picture["controls"] = [c for c in snapshots if max(start, tab or start) < c["us"]
                                   and c["published_us"] < cutoff]
        result["a1"] = picture
        result["visual_without_context_write"] = (
            bool(picture["first"] and tab and not probes["cluster.context"])
            if picture and picture["comparison"] and probes["cluster.context"] is not None
            and probes["fade.tab.dest"] is not None else None)
        results.append(result)
    return dict(run=directory.name, instance=browser["instance"], origin_us=origin, end_us=end,
                transport=transport, coverage=coverage, bc_reference=reference, image_issues=issues,
                selections=results)


WINDOWS = ((4, 146), (254, 396))
PARAMETERS = {"fade.tab.duration": ("value", 150), "fade.long_delay": ("value", 0), "fade.delay": ("rcx", 100)}
AUDIO_VALUES = {
    "mmi.request.event": "rsi", "sync.accept": "rsi", "sync.configured": "rax", "sync.display": "rsi",
    "sync.focus": "r12", "fade.tab.start": "rdi", "fade.tab.dest": "value", "fade.mode.dest": "value",
    "cluster.context": "rsi",
}
AUDIO_PROBES = {
    *AUDIO_VALUES, *PARAMETERS, *video_audit.VISIBILITY, "anim.raw", "anim.step", "main.show",
    "fade.sample", "fade.window", "app.event",
}


def audio_recording(directory):
    """Cross-check the saved Audio events against their original trace lines and summary counts."""
    retention.check_run(directory)
    args = load(directory, "experiment")["args"]
    if args["name"] != directory.name:
        raise ValueError("Directory and experiment disagree")
    totals = load(directory, "totals")
    sites = {str(i).encode(): site for i, site in enumerate(load(directory, "sites"))
             if site["label"] in AUDIO_PROBES}
    rows = {name: {} for name in sorted(AUDIO_PROBES)}
    ends = []
    for row in retention.timeline(directory):
        name = row["name"]
        if name == "observation.end":
            ends.append(row["us"])
        if name in rows:
            if row["n"] in rows[name]:
                raise ValueError(f"Duplicate timeline ordinal at {name}")
            rows[name][row["n"]] = row
    if len(ends) != 1:
        raise ValueError("Expected one observation.end in the timeline")
    end, = ends
    summaries = {}
    with retention.reader(directory / "lifecycle.trace") as stream:
        origin = int(stream.readline().split()[1])
        for line, raw in enumerate(stream, 2):
            kind, index, *fields = raw.split()
            if kind == b"end":
                if fields or stream.read(1):
                    raise ValueError("Unexpected data after lifecycle end")
                finish = int(index)
                break
            if index not in sites or kind == b"boot":
                continue
            site = sites[index]
            name, regs = site["label"], site["regs"]
            if kind == b"sum":
                count, last, translations, mismatches = map(int, fields)
                if name in summaries:
                    raise ValueError(f"Duplicate trace summary at {name}")
                summaries[name] = dict(count=count, last_us=last-origin if last else None,
                                       translations=translations, mismatches=mismatches)
                continue
            stamp, cpu, n = map(int, fields[:3])
            event = rows[name].get(n)
            if regs == ["mem"] and kind in (b"rd", b"wr"):
                address, size, value, pa, device = fields[3:]
                values = dict(access=kind.decode(), address=int(address, 16), size=int(size),
                              value=int(value, 16), pa=int(pa, 16), device=device.decode())
            elif kind == b"pc":
                values = dict(zip(regs, (int(v, 16) for v in fields[3:]), strict=True))
            else:
                raise ValueError(f"Unexpected probe type at line {line}")
            if event != dict(name=name, us=stamp-origin, cpu=cpu, n=n, **values):
                raise ValueError(f"Trace and timeline disagree at {name} #{n}, line {line}")
            event["line"] = line
        else:
            raise ValueError("Unclosed lifecycle trace")
    stop = sync.observation_end(directory)
    if not stop or not 0 < end == stop - origin <= finish - origin:
        raise ValueError("Observation and lifecycle clocks disagree")
    coverage, events = {}, {}
    for name, indexed in rows.items():
        total = summaries.get(name)
        if total != totals.get(name):
            raise ValueError(f"Trace and totals disagree at {name}")
        ordered = sorted(indexed.values(), key=lambda e: e["us"])
        if not total:
            status = "not_instrumented"
        elif (total["mismatches"] or any("line" not in e or not 1 <= e["n"] <= total["count"] for e in ordered)
              or (ordered and not total["translations"])):
            status = "incomplete"
        elif len(ordered) != total["count"]:
            status = "sampled" if name in PARAMETERS else "incomplete"
        elif (ordered and ordered[-1]["us"] != total["last_us"]) or (
                name != "app.event" and any(e["n"] != i for i, e in enumerate(ordered, 1))):
            status = "incomplete"
        else:
            status = "observed" if ordered else "no_hits"
        coverage[name] = dict(status=status, rows=len(ordered), total=total and total["count"])
        events[name] = ([r for r in ordered if 0 <= r["us"] <= end]
                        if status in ("observed", "no_hits", "sampled") else None)
    if any(str(options.get("app_trace")) != "True" for options in (args, load(directory, "run")["options"])):
        events["app.event"] = None
        coverage["app.event"]["status"] = "not_instrumented"
    return origin, end, args, events, coverage


def point(row, start, **fields):
    return dict(line=row["line"], n=row["n"], delay_us=row["us"]-start, **fields)


def audio_steps(rows, start, tab, stop):
    """Freeze the SW0088 prediction before looking at samples, writes or visibility."""
    steps = []
    elapsed = 0
    for row in rows:
        if not tab < row["us"] < stop:
            continue
        if not sync.unsigned(row["rdx"]) or (steps and (
                row["n"] != steps[-1]["n"] + 1 or row["us"]-start <= steps[-1]["delay_us"])):
            raise ValueError("Invalid or discontinuous animation steps")
        elapsed += row["rdx"]
        margins = [min(elapsed-low, high-elapsed) for low, high in WINDOWS]
        window = next((i for i, margin in enumerate(margins, 1) if margin >= 0), None)
        steps.append(point(row, start, delta_ms=row["rdx"], elapsed_ms=elapsed,
                           since_tab_start_us=row["us"]-tab, window=window, margin_ms=max(margins)))
        if elapsed >= 400:
            return steps, any(s["window"] for s in steps)
    return steps, None


def float32(bits):
    return struct.unpack("<f", struct.pack("<I", bits))[0]


def animation_clock(events, steps, start, tab, stop, missing):
    """The first delta can include time before tab start. Never derive it from a host interval."""
    raw_before = None
    parameters = {}
    if not steps:
        return raw_before, parameters
    n = steps[0]["n"] - 1
    raw = {e["n"]: e for e in events["anim.raw"] or [] if e["us"] < stop}
    if n in raw and raw[n]["us"] < tab:
        raw_before = point(raw[n], start, before_start_us=tab-raw[n]["us"])
    else:
        missing.append("prior_anim_raw")
    for step in steps:
        prev, current = raw.get(step["n"]-1), raw.get(step["n"])
        if prev and current:
            step["raw_delta_ms"] = current["rax"] - prev["rax"]
            if step["raw_delta_ms"] != step["delta_ms"]:
                raise ValueError("Animation step and raw clock disagree")
    for name, (key, expected) in PARAMETERS.items():
        local = [r for r in events[name] or [] if n <= r["n"] <= steps[-1]["n"] and r["us"] < stop]
        if (len(local) != len(steps)+1 or local[0]["us"] >= tab
                or any(r["n"] != i or r[key] != expected for i, r in enumerate(local, n))):
            missing.append("unverified:" + name)
        else:
            parameters[name] = point(local[0], start, value=expected)
    return raw_before, parameters


def window_checks(samples, gates, steps, start, tab):
    """A plateau need not emit a sample at every step. Join checks by ordinal, then by time."""
    if samples is None or gates is None or len(samples) != len(gates):
        return None
    checks = []
    previous = tab
    for sample, gate in zip(samples, gates):
        if sample["n"] != gate["n"] or not previous < sample["us"] < gate["us"]:
            return None
        value = float32(sample["value"])
        if not 0 <= value <= 1 or gate["rdx"] not in (0, 1):
            raise ValueError("Invalid fade sample or window")
        step = next((s for s in reversed(steps) if s["delay_us"] < sample["us"]-start), None)
        # Compare float32 to float32 at the two strict boundaries (F3).
        opened = float32(0x3ca3d70a) < value < float32(0x3f7ae148)
        checks.append(point(gate, start, sample=value, sample_line=sample["line"],
                            sample_delay_us=sample["us"]-start, opened=gate["rdx"],
                            elapsed_ms=step["elapsed_ms"] if step else 0,
                            agrees=(gate["rdx"] == opened == bool(step and step["window"]))))
        previous = gate["us"]
    return checks


def audio_visibility(rows, start, tab):
    """Pair the four probes for one evaluation. A result from another mode is not Audio."""
    groups = [rows[name] for name in video_audit.VISIBILITY]
    if any(not group for group in groups) or len({len(group) for group in groups}) != 1:
        return None
    first = after_tab = None
    count = 0
    for fade, fsg, gate, result in zip(*groups):
        if (not fade["n"] == fsg["n"] == gate["n"] == result["n"]
                or not fade["us"] <= fsg["us"] <= gate["us"] <= result["us"]):
            return None
        flags = [gate[k] for k in ("rdi", "rsi", "rdx", "rax")]
        value = float32(fade["value"])
        if not 0 <= value <= 1 or result["rcx"] not in (0, 1):
            raise ValueError("Invalid visibility observation")
        row = point(result, start, gates=flags, result=result["rcx"], fade=value, fsg=fsg["value"])
        if tab is not None and fade["us"] > tab and after_tab is None:
            after_tab = row
        if result["rcx"] != int(flags[2:] == [1, 1]):
            return None
        if result["rcx"] == 1 and flags[:2] == [4, 4]:
            if value < float32(0x3f4ccccd) or fsg["value"] != 0:
                return None
            first = first or row
            count += 1
    return dict(evaluations=len(groups[0]), audio_visible=count, first_visible=first,
                first_after_tab=after_tab, last=row)


def audio_fade(events, start, stop):
    """Separate an unobserved, cut or competing selection from a measured miss."""
    rows = {name: None if items is None else [e for e in items if start < e["us"] < stop]
            for name, items in events.items()}
    selections, starts = rows["sync.display"], rows["fade.tab.start"]
    selected = bool(selections) and len(selections) == 1 and selections[0]["rsi"] == 32
    tab = starts[0]["us"] if starts and len(starts) == 1 else None
    steps = prediction = raw_before = checks = None
    parameters = {}
    missing = [key for key, group in rows.items() if group is None]
    if selected and tab and selections[0]["us"] < tab and rows["anim.step"] is not None:
        steps, prediction = audio_steps(rows["anim.step"], start, tab, stop)
        if prediction is None:
            missing.append("complete_400ms_cycle")
        raw_before, parameters = animation_clock(events, steps, start, tab, stop, missing)
        if len(parameters) != len(PARAMETERS):
            prediction = None
        checks = window_checks(rows["fade.sample"], rows["fade.window"], steps, start, tab)

    def values(name, key):
        if rows[name] is not None:
            return [point(e, start, value=e[key]) for e in rows[name]]

    def before(name, key):
        return next((e[key] for e in reversed(events[name] or []) if e["us"] < start), None)

    probes = {name: values(name, key) for name, key in AUDIO_VALUES.items()}
    app = rows["app.event"]
    app22 = None if app is None else [point(e, start, queue=e["r13"]) for e in app if e["rax"] == 0x22]
    mode, tabs, context = (probes[name] for name in ("fade.mode.dest", "fade.tab.dest", "cluster.context"))
    tab4 = next((e["us"] for e in rows["fade.tab.dest"] or [] if e["value"] == 4), None)
    visibility = audio_visibility(rows, start, tab4)
    if visibility is None:
        missing.append("paired_visibility")
    initial = before("cluster.context", "rsi")
    if initial is None:
        missing.append("prior_context")
    stage = "incomplete"
    if selections == []:
        stage = "no_display"
    elif (selections and not selected) or (starts and len(starts) > 1):
        stage = "ambiguous_selection"
    elif selected and not starts:
        missing.append("fade_start")
    elif selected and tab <= selections[0]["us"]:
        stage = "unordered_selection"
    elif initial == 32:
        stage = "already_audio"
    elif not checks or not steps or checks[0]["elapsed_ms"] != 0 or (
            checks[-1]["elapsed_ms"] != steps[-1]["elapsed_ms"] or checks[-1]["sample"] != 1):
        missing.append("complete_window_checks")
    elif prediction is not None and None not in (mode, tabs, context, initial):
        opened = [c for c in checks if c["opened"]]
        consistent = (checks[0]["sample"] == 1 and all(c["agrees"] for c in checks)
                      and {s["elapsed_ms"] for s in steps if s["window"]} == {c["elapsed_ms"] for c in opened}
                      and len(tabs) == 1 and tab4 is not None and tab4 > tab)
        stage = "inconsistent"
        if consistent and not prediction and not mode and not context and not app22:
            stage = "window_skipped"
        if (consistent and prediction and mode and all(m["value"] == 4 for m in mode)
                and len(context) == 1 and context[0]["value"] == 32
                and opened[0]["delay_us"] < mode[0]["delay_us"] < context[0]["delay_us"]):
            stage = "context_written"
    return dict(stage=stage, missing=missing, context_before=initial,
                mode_before=before("media.visibility.gates", "rdi"), tab_before=before("media.visibility.gates", "rsi"),
                main_show_before=before("main.show", "rsi") is not None if events["main.show"] is not None else None,
                parameters=parameters, raw_before=raw_before,
                steps=steps, predicted_mode_4=prediction, checks=checks, probes=probes, app22=app22,
                visibility=visibility)


def audio_button(directory, browser, samples, requests, start, stop, timing, missing):
    log, status = sync.read_rows(directory / "browser.jsonl")
    if status != "ok":
        missing.append("browser.jsonl:" + status)
        return None
    actions = [dict(line=i, **r) for i, r in enumerate(log, 1)
               if r.get("event") in ("click", "rejected")]
    if (any(not browser["started_us"] <= a["requested_us"] <= a["host_us"] <= browser["stopped_us"]
            for a in actions) or any(a["host_us"] >= b["requested_us"] for a, b in zip(actions, actions[1:]))):
        raise ValueError("Overlapping or stale browser actions")
    first = next((a for a in actions if a["menu"] == "Audio"
                  and (start is None or a["requested_us"] <= start)), None)
    result = dict(first_audio_action=first, click=None, trigger_sample=None)
    if start is None:
        return result
    # requested_us precedes the insert. The click log itself can be written later.
    last = next((a for a in reversed(actions) if a["requested_us"] <= start), None)
    until = min((a["requested_us"] for a in actions if a["requested_us"] > start), default=browser["stopped_us"])
    if (not last or last["event"] != "click" or last["menu"] != "Audio" or last["host_us"] >= stop
            or sum(last["requested_us"] <= r["host_us"] < until for r in requests) != 1):
        missing.append("unique_audio_click")
        return result
    click = dict(last, marker=None)
    if samples:
        clicks, _, _ = timing.click_trace(directory, browser, {s["host_us"]: s for s in samples}, requests)
        if start in clicks and clicks[start]["line"] == last["line"]:
            click["marker"] = clicks[start]["marker"]
    if not click["marker"]:
        missing.append("heartbeat_marker")
    elif click["marker"].startswith("beat-menu-"):
        # click_trace has verified the marker, the exact FPK sample and the advancing J285 counter.
        with retention.reader(directory / click["marker"]) as stream:
            _, issued = map(json.loads, stream)
        sample = issued["fpk"]
        result["trigger_sample"] = dict(line=samples.index(sample)+1, delay_us=sample["host_us"]-start,
                                        to_queue_us=click["requested_us"]-sample["host_us"])
    screens = [dict(line=i, delay_us=r["host_us"]-start, active=r.get("active"), reply=r.get("reply"))
               for i, r in enumerate(log, 1) if r.get("event") == "screen" and start < r["host_us"] < min(until, stop)]
    result.update(click=click, queue_delay_us=click["requested_us"]-start, click_delay_us=click["host_us"]-start,
                  first_active=next((r for r in screens if r["active"] == "Audio"), None),
                  last_screen=screens[-1] if screens else None)
    return result


def audio_status(states, samples, start, stop, origin):
    """Long-window observations never enter sync.transition."""
    begin, end = start-origin, stop-origin
    sides = {side: display(states[side], begin, end, 32, 8) for side in sync.SIDES}
    initial = pair_at({s: side["before"] for s, side in sides.items()}, begin)
    pair = first_pair(states, begin, end, 32)
    for data in sides.values():
        for key in ("before", "first_target", "last"):
            if row := data[key]:
                row = data[key] = row.copy()
                row["delay_us"] = row.pop("us")-begin
                row["first_byte_delay_us"] = row.pop("first_us")-begin
    first = before = None
    for i, row in enumerate(samples, 1):
        if row["host_us"] >= stop:
            break
        context = sync.paired_context(row) if all(row[s]["display"] for s in sync.SIDES) else None
        sample = dict(line=i, delay_us=row["host_us"]-start, ready=row["ready"], context=context)
        if row["host_us"] < start:
            before = sample
        elif row["host_us"] > start and context == 32 and first is None:
            first = sample
    return dict(displays=sides, initial_pair=initial, sample_before=before, first_audio_sample=first,
                first_pair_delay_us=pair-begin if pair is not None else None,
                stable_pair=(pair is not None and all(s["stable_to_end"] for s in sides.values()))
                if all(s["reports"] for s in sides.values()) else None)


def audio_phase(timing, states, beats, controls, origin, start, button, missing):
    def at(stamp):
        t = stamp-origin
        displays = {s: dict(before=next((r for r in reversed(states[s]) if r["us"] < t), None)) for s in sync.SIDES}
        return timing.phase(t, beats, displays, controls)

    phase = dict(insert=at(start))
    if button and button["click"]:
        phase.update(queue=at(button["click"]["requested_us"]), click=at(button["click"]["host_us"]))
    for side in sync.SIDES:
        if phase["insert"][side]["heartbeat_age_us"] is None:
            missing.append(side + ":heartbeat")
        gaps = [b[1]-a[0] for a, b in zip(beats[side], beats[side][1:])]
        phase["insert"][side].update(run_intervals=len(gaps),
                                     run_gaps_at_or_above_limit=sum(g >= sync.BEAT_US for g in gaps))
    return phase


def audio_wire(timing, packets, start, stop, response, missing):
    wire = timing.exchange(packets, start, stop, 32, response)
    chain = (e for e in packets if start <= e["host_us"] and e["first_us"] < stop)
    for entry, event in zip(wire.get("packets", []), chain):
        entry.update(side=event["side"], id=event["id"], first_byte_delay_us=event["first_us"]-start,
                     byte2=int(event["value"][4:6], 16))
    if wire["status"] != "reply_observed":
        missing.append("uart_exchange")
    elif any(p["peer_acked"] is not True for p in wire["packets"]):
        missing.append("verified_peer_acks")
    if response is not None:
        limit = min((e for e in packets if e["subtype"] in (1, 9) and response < e["first_us"] < stop),
                    key=lambda e: e["first_us"], default=None)
        wire["short_window_us"] = (limit["first_us"] if limit else stop) - start
        wire["next_request"] = {k: limit[k] for k in ("side", "id", "line", "subtype")} if limit else None
    return wire


def first_audio(directory):
    """Inspect one closed run, keeping raw delivery distinct from the original sync verdict."""
    if __package__:
        from . import menu_timing as timing
    else:
        import menu_timing as timing

    retention.check_run(directory)
    before = timing.snapshot(directory)
    origin, end, args, events, coverage = audio_recording(directory)
    browser, rows = browser_session(directory, allow_empty=True)
    states, requests, confirmed, transport = serial(directory, origin)
    samples, sample_status = sync.read_rows(directory / "fpk-samples.jsonl", samples=True)
    missing = [] if sample_status == "ok" else ["fpk-samples.jsonl:" + sample_status]
    if any(r["outcome"] in ("invalid_request", "ambiguous_session")
           or not origin < r["host_us"] < origin + end for r in requests):
        raise ValueError("Invalid, ambiguous or out-of-run selection")
    report = dict(run=directory.name, instance=browser["instance"], clock="host CLOCK_MONOTONIC",
                  clock_divisor=args.get("clock_divisor"), origin_us=origin, observation_end_us=origin+end,
                  missing=missing, transport=transport, coverage=coverage, windows_ms=WINDOWS,
                  limits_us=dict(heartbeat=sync.BEAT_US, display=sync.STATUS_US,
                                 attempt=sync.ATTEMPT_US, total=2*sync.ATTEMPT_US))
    index = next((i for i, request in enumerate(requests) if request["context"] == 32), None)
    if index is None:
        missing.append("audio_insert")
        if not rows:
            missing.append("rudi-browser.jsonl")
        report.update(status="no_audio_insert" if rows else "unverified",
                      button=audio_button(directory, browser, samples, requests, None, None, timing, missing))
    else:
        request = requests[index]
        start = request["host_us"]
        line, insert = next((i, r) for i, r in enumerate(rows, 1) if r["host_us"] == start
                            and r.get("direction") == "HMI" and r.get("command") == "insert"
                            and r.get("path") == "/mmidisplayrequests")
        stop = min(origin+end, browser["stopped_us"],
                   requests[index+1]["host_us"] if index+1 < len(requests) else origin+end,
                   next((r["host_us"] for r in rows if r["host_us"] > start
                         and r.get("connection") != request["connection"]), origin+end))
        _, stop = sync.response_subscription(rows, insert, stop)
        wire = phase = None
        if transport["timed"] and transport["bridge"] == "ok":
            packets, beats, controls, _, _ = timing.serial(directory, origin)
            for side, history in controls.items():
                reset = max((e["line"] for e in history if e["kind"] in ("rstp_init", "init")
                             and origin + e["from_origin_us"] < start), default=0)
                states[side] = [row for row in states[side] if row["line"] > reset]
            stop = min((origin + e["from_origin_us"] for side in controls.values() for e in side
                        if e["kind"] in ("rstp_init", "init") and start <= origin + e["from_origin_us"] < stop),
                       default=stop)
        else:
            packets = None
            missing.append("uart_timing")
        if stop <= start:
            raise ValueError("Empty Audio observation window")
        button = audio_button(directory, browser, samples, requests, start, stop, timing, missing)
        replies, response = timing.responses(rows, request, stop)
        receipts = [dict(line=i, delay_us=r["host_us"]-start) for i, r in enumerate(rows, 1)
                    if start < r["host_us"] < stop and r.get("connection") == request["connection"]
                    and r.get("direction") == "P3853" and r.get("path") == "/mmidisplayrequests"
                    and r.get("type") == "actionResponse" and sync.unsigned(r.get("requestId"))
                    and r["requestId"] == request["requestId"]
                    and r.get("statusCode") == 201]
        if len(receipts) != 1:
            missing.append("unique_insert_201")
        if response is None:
            missing.append("matching_200")
        if packets is not None:
            wire = audio_wire(timing, packets, start, stop, response, missing)
            phase = audio_phase(timing, states, beats, controls, origin, start, button, missing)
        statuses = audio_status(states, samples, start, stop, origin)
        if packets is None:
            statuses["displays"] = None
        else:
            for side, data in statuses["displays"].items():
                if not data["reports"]:
                    missing.append(side + ":display")
        report.update(status="observed", insert_us=start, insert_line=line, prior_inserts=index, stop_us=stop,
                      button=button, phase=phase, wire=wire, statuses=statuses,
                      rudi=dict(insert=insert, retrieve=request["retrieve"], receipts_201=receipts,
                                observed_responses=replies, matching_200_delay_us=response-start if response else None),
                      sync=dict(outcome=request["outcome"], uart=request["uart"]["status"],
                                insert_201=request["insert_201"], session_match=request["uart"].get("session_match"),
                                confirmed_change=start in confirmed, confirmed_changes_in_run=len(confirmed)),
                      fade=audio_fade(events, start-origin, stop-origin))
    if before != timing.snapshot(directory):
        raise ValueError("Recording changed during analysis")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--first-audio", action="store_true", help="Report the first Audio insert without A1 analysis")
    try:
        args = parser.parse_args()
        report = first_audio(args.directory) if args.first_audio else analyze(args.directory)
        print(json.dumps(report, indent=2, allow_nan=False))
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, struct.error) as error:
        parser.error(str(error))
