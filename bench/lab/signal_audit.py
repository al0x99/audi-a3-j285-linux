"""Describe three simulated signal requests in one explicit, closed Linux run.

All *_us fields are absolute host CLOCK_MONOTONIC microseconds. Only SPI
ACKs identify a command. Probe matches describe the half-open issue windows,
including samples before an ACK. Exit 0 means the audit could be read.
For a matching payload, later_reads excludes ties and stops at the next
copy start or window end. app_n=None denotes a copy without an APP link.
"""
import argparse
from collections import defaultdict
import json
import math
from pathlib import Path
import re

from loader import load, require
import signal_probes


VALUES = {1: (82, 98, 82), 2: (3, 4, 3), 3: (2573, 842, 2573)}
SIGNALS = {1: "oil", 2: "gear", 3: "range"}
ACK = re.compile(rb"KSS signal us=(\d+) virtual_ms=-?\d+ sample_ms=-?\d+ "
                 rb"mode=(\d+) value=(\d+) seq=(\d+) command=(\d+)\n")


def _shift_records(root, plan):
    """Reconstruct signal receipts only after checking both sides of each request."""
    import drive

    reference = drive._plan_report("shift", None)
    require(not any((root / f).exists() for f in ("scenario.json", "signal-plan.json"))
            and all(plan[k] == v for k, v in reference.items())
            and plan["clock"] == "CLOCK_MONOTONIC" and len(plan["records"]) == 3,
            "Expected only the three simulated urban shift plateaus")
    limits = reference["limits"]
    first = {}
    with (root / "qemu.log").open("rb") as stream:
        for line in stream:
            require(not line.startswith(b"KSS wheel "), "Unexpected steering input during a paired shift")
            if not line.startswith(b"KSS instruments "):
                continue
            match = drive.INSTRUMENT_ACK.fullmatch(line)
            require(match, "Malformed instrument receipt")
            stamp, kmh, rpm, seq, command = map(int, match.groups())
            require(seq <= 255 and 0 <= command <= 3 and command >= max(first, default=0),
                    "Out-of-order instrument receipt")
            target = reference["plan"][command - 1]["target"] if command else dict(speed_kmh=0, tach_rpm=0)
            require((kmh, rpm) == (target["speed_kmh"], target["tach_rpm"]), "Unexpected instrument level")
            if command:
                first.setdefault(command, (stamp, seq))
    require(list(first) == [1, 2, 3], "Missing first instrument receipts")
    previous = plan["origin_us"]
    result = []
    for expected, item in zip(reference["plan"], plan["records"], strict=True):
        i = expected["command"]
        v, s = item["vehicle"], item["signal"]
        span = s["return_us"] - v["issue_us"]
        skew = abs(v["spi_us"] - s["spi_us"])
        deadline = v["issue_us"] + limits["timeout_us"]
        require(item["status"] == "paired" and item["delivery"] == "both" and item["seq"] == i
                and all(item[k] == val for k, val in expected.items())
                and item["issued"] == item["spi_confirmed"] == ["vehicle", "signal"]
                and all(type(part[k]) is int for part in (s, v) for k in
                        ("issue_us", "return_us", "ack_seen_us", "spi_us", "spi_seen_us", "spi_seq"))
                and type(v["request_us"]) is int and first[i] == (v["spi_us"], v["spi_seq"])
                and previous <= item["due_us"] <= v["issue_us"] <= v["request_us"] <= v["return_us"]
                <= s["issue_us"] <= s["return_us"] <= deadline == item["deadline_us"]
                and v["request_us"] <= v["spi_us"] <= min(v["ack_seen_us"], v["spi_seen_us"])
                and s["issue_us"] <= s["spi_us"] <= s["ack_seen_us"] == s["spi_seen_us"]
                and span == item["issue_span_us"] <= limits["issue_span_us"]
                and skew == item["spi_skew_us"] <= limits["spi_skew_us"], f"Invalid paired shift {i}")
        previous = max(v["ack_seen_us"], v["spi_seen_us"], s["spi_seen_us"])
        require(previous <= min(deadline, plan["finished_us"]), "Late paired delivery")
        result.append(dict(s, command=i, value=item["value"]))
    return result


def _plan(root, shift):
    plan = load(root / ("shift-plan.json" if shift else "signal-plan.json"))
    if shift:
        plan = dict(plan, scenario="gear", records=_shift_records(root, plan))
    mode, records = plan["mode"], plan["records"]
    origin = load(root / "x86.json")["host_us"]
    ends = [t for t, name in load(root / "host.json") if name == "observation.end"]
    require(len(ends) == 1, "Expected one observation.end")
    end, finished = ends[0], plan["finished_us"]
    require(plan["run"] == root.name and plan["status"] == "delivered"
            and type(mode) is int and mode in VALUES and isinstance(records, list) and len(records) == 3,
            "Expected a delivered three-command signal plan for this run")
    require(all(type(t) is int for t in (origin, plan["origin_us"], finished, end))
            and 0 <= origin == plan["origin_us"] <= finished <= end, "Inconsistent host clock")
    previous = origin - 1
    for i, record in enumerate(records, 1):
        require(all(type(record[k]) is int for k in ("command", "value", "issue_us", "ack_seen_us"))
                and record["command"] == i and record["value"] == VALUES[mode][i - 1]
                and previous < record["issue_us"] <= record["ack_seen_us"] <= finished
                and record["ack_seen_us"] < end, f"Inconsistent signal request {i}")
        previous = record["ack_seen_us"]
    return plan, end


def _acks(path, mode):
    """A held level can generate several SPI ACKs with the same command."""
    rows = []
    with path.open("rb") as stream:
        for line_no, line in enumerate(stream, 1):
            if b"KSS signal" not in line:
                continue
            match = ACK.fullmatch(line)
            require(match, f"Malformed KSS signal at line {line_no}")
            stamp, signal, value, seq, command = map(int, match.groups())
            require(signal == mode and 1 <= command <= 3 and value == VALUES[mode][command - 1]
                    and seq <= 255 and (not rows or rows[-1]["us"] <= stamp),
                    f"Inconsistent KSS signal at line {line_no}")
            rows.append(dict(us=stamp, command=command, seq=seq))
    return rows


def _expected(mode, value):
    name = SIGNALS[mode]
    raw = value + 60 if mode == 1 else value
    probes = {f"kss.{name}": dict(value=raw, status=0), f"ipc.{name}": dict(status=0),
              f"ipc.{name}.raw": dict(value=raw)}
    if mode == 1:
        payload = dict(value=value, valid=1, visible=1, unit=0)
    elif mode == 2:
        probes["kss.gear.position"] = dict(value=4, status=0)
        probes["ipc.gear.position"] = dict(value=4)
        payload = dict(value=value, position=4)
    else:
        probes["kss.range.profile"] = dict(value=1, status=0)
        probes["ipc.range.profile"] = dict(status=0)
        probes["range.profile"] = dict(value=1)
        probes["range.selected"] = dict(slot=1, value=value)
        payload = dict(value=value // 10, valid=1, unit=0, symbol=0)
    reads = {f"{name}.read": dict(value=payload["value"])}
    if mode == 2:
        reads["gear.position.read"] = dict(value=4)
    return probes, payload, reads


def _hits(rows, expected, origin):
    times = [origin + r["us"] for r in rows if expected.items() <= r.items()]
    return dict(expected=expected, observed=len(rows), matches=len(times),
                first_match_us=times[0] if times else None, last_match_us=times[-1] if times else None)


def _window(record, stop, trace, acks):
    start, origin, mode = record["issue_us"], trace["origin_us"], trace["mode"]
    command, value = record["command"], record["value"]
    wire = [a for a in acks if a["command"] == command and start <= a["us"] < stop]
    spi = dict(count=len(wire), first=wire[0] if wire else None, last=wire[-1] if wire else None,
               by_ack_seen=bool(wire and wire[0]["us"] <= record["ack_seen_us"]))
    samples = defaultdict(list)
    for row in trace["samples"]:
        if start <= origin + row["us"] < stop:
            samples[row["name"]].append(row)
    packets = {hex(i): sum((e["rdi"] & 0xffff) == i for e in samples["l4c.packet"])
               for i in signal_probes.L4C_IDS[mode]}
    probes, payload, reads = _expected(mode, value)
    hits = {name: _hits(samples[name], expected, origin) for name, expected in (probes | reads).items()}
    decoded = hits[f"kss.{SIGNALS[mode]}"]["first_match_us"]
    event = signal_probes.EVENTS[mode][-1]
    dispatches = {r["n"]: origin + r["us"] for r in trace["app"] if r["queue"] == 3 and r["event"] == event}
    copies = []
    for i, copy in enumerate(trace["copies"]):
        begin, done = origin + copy["start_us"], origin + copy["us"]
        if not start <= begin <= done < stop:
            continue
        # Any new MOVS, including an unlinked or invalid one, ends the read window.
        until = stop
        if i + 1 < len(trace["copies"]):
            until = min(stop, origin + trace["copies"][i + 1]["start_us"])
        app_us = dispatches.get(copy["app_n"])
        item = dict(copy, start_us=begin, us=done, app_us=app_us,
                    app_in_window=app_us is not None and start <= app_us <= begin,
                    earlier_decoder_match_seen=decoded is not None and decoded < begin,
                    payload_matches=payload.items() <= copy.items(), read_until_us=until)
        if "value" in item and not math.isfinite(item["value"]):
            item["value"] = None
        if item["payload_matches"]:
            item["later_reads"] = {
                name: _hits([r for r in samples[name] if done < origin + r["us"] < until], expected, origin)
                for name, expected in reads.items()}
        copies.append(item)
    return dict(command=command, value=value, issue_us=start, ack_seen_us=record["ack_seen_us"],
                window_end_us=stop, spi_ack=spi, l4c_packets=packets, probes=hits, hmi_event=event,
                queue3_events=sum(start <= t < stop for t in dispatches.values()),
                expected_payload=payload, copies=copies)


def audit(directory, *, shift=False):
    root = Path(directory)
    require(re.fullmatch(r"L[0-9]{3,5}", root.name) and not any(root.glob("vm-*")),
            "Expected an explicit closed L-number directory")
    plan, end = _plan(root, shift)
    trace = signal_probes.summary(root)
    mode, records = plan["mode"], plan["records"]
    args = load(root / "experiment.json")["args"]
    command = load(root / "run.json")["command"]
    devices = [part.split(",") for part in command if part.startswith("apollo-spi1,")]
    require(len(devices) == 1 and args.get("lab_signal") == SIGNALS[mode] == plan["scenario"]
            and "-scan-signals-" in args["profile"] and args["input"] == "True"
            and [opt for opt in devices[0] if opt.startswith("x-lab-signal=")] == [f"x-lab-signal={mode}"]
            and "x-vehicle-input=on" in devices[0], "Expected the selected KSS input in the actual device")
    require(trace["run"] == root.name and trace["mode"] == mode and trace["clock"] == "CLOCK_MONOTONIC"
            and plan["origin_us"] <= trace["origin_us"] <= records[0]["issue_us"],
            "Signal plan and lifecycle trace disagree")
    acks = _acks(root / "qemu.log", mode)
    stops = [r["issue_us"] for r in records[1:]] + [end]
    commands = [_window(r, stop, trace, acks) for r, stop in zip(records, stops, strict=True)]
    for row, item in zip(records, commands, strict=True):
        acknowledged = item["spi_ack"]
        require(acknowledged["by_ack_seen"] and acknowledged["first"]["us"] == row["spi_us"]
                and acknowledged["first"]["seq"] == row["spi_seq"], "SPI receipt differs from the host plan")
    return dict(run=root.name, mode=mode, signal=SIGNALS[mode], clock=trace["clock"],
                origin_us=plan["origin_us"], lifecycle_origin_us=trace["origin_us"],
                host_status=plan["status"], finished_us=plan["finished_us"], observation_end_us=end,
                commands=commands, unassigned_spi_acks=len(acks) - sum(c["spi_ack"]["count"] for c in commands),
                unassigned_copies=len(trace["copies"]) - sum(len(c["copies"]) for c in commands),
                omitted=trace["omitted"],
                scope="Absolute host us. Only SPI ACKs carry command IDs. kss.* probes observe the decoder. "
                      "Counts at sparse sites are lower bounds. Omissions cover the full trace "
                      "and all IDs for l4c.packet. "
                      "No causal, rendering or vehicle verdict.")


# Exact RGB regions reviewed on the native A1 output of SW0088 Classic.
# Same-run annotations calibrate a label, never independently validate it.
# Coordinates are [left, top, right, bottom) on the 1920x720 plane.
REGIONS = {
    "gear": ((255, 310, 487, 436), "L115", {
        "8630f72350f021fce6d61ebd24af9b7f5731983c3da4df946d83c1947c454d28": 3,
        "0833ba645d4732a22e46347a134d5ad9c1d0ce75e4f95ec46eb46c4f7a592033": 4,
    }),
    "range": ((625, 92, 783, 140), "L116", {
        "096abe2212611a1382fc31d6d85878e62e1f82db2104289df08034277e250e8c": 257,
        "8e0a3612bc81045d0dcc4959092530f4ac01f1212e5602f702bf465b61cb9c50": 84,
    }),
}


def _regions(directory, result, *, shift=False):
    from hashlib import sha256
    import numpy as np
    import wheel_geometry

    origin, end, inputs, events = wheel_geometry.recording(directory)
    require(len(inputs) == (3 if shift else 0), "Unexpected number of simultaneous driving commands")
    require(result["lifecycle_origin_us"] == origin and result["observation_end_us"] == origin + end,
            "The signal and presentation clocks disagree")
    frames, missing, coverage = wheel_geometry.latches(directory, events, origin, end)
    visible = {p["latch"] for p in events["gpu.present"] if p["different"] and 0 <= p["us"] < end}
    coverage.update(visible_latches=len(visible), missing_visible_latches=sorted(visible.intersection(missing)))
    regions = {name: dict(box=box, reference=reference, calibration_only=directory.name == reference,
                          spans=[]) for name, (box, reference, _) in REGIONS.items()}
    digests = {}
    for frame in frames:
        key = frame["sha256"]
        if key not in digests:
            raw = frame["source"].read()
            require(len(raw) == 1920*720*4 and sha256(raw).hexdigest() == key, "Invalid A1 pixels")
            plane = np.frombuffer(raw, np.uint8).reshape((720, 1920, 4))
            digests[key] = {name: sha256(plane[y:b, x:r, 2::-1].tobytes()).hexdigest()
                            for name, ((x, y, r, b), _, _) in REGIONS.items()}
        for name, digest in digests[key].items():
            spans = regions[name]["spans"]
            if not spans or spans[-1]["sha256"] != digest or spans[-1]["last_latch"] + 1 != frame["latch"]:
                spans.append(dict(sha256=digest, value=REGIONS[name][2].get(digest),
                                  first_latch=frame["latch"], first_us=origin + frame["us"],
                                  first_published_us=origin + frame["published_us"]))
            spans[-1].update(last_latch=frame["latch"], last_us=origin + frame["us"],
                             last_published_us=origin + frame["published_us"])

    return dict(coverage=coverage, regions=regions,
                scope="A1 Classic. A hash match identifies only this region, not a causal response. "
                      "Null means unrecognized. Spans split on a missing latch or changed pixels.")


def _paired_terminals(root, result):
    """Intersect complete Classic terminal blocks, never individual instrument sightings."""
    import digit_speed
    import proof

    plan = load(root / "shift-plan.json")
    instruments = proof.analyze(root)
    origin = instruments["origin_us"]
    labels, sources = digit_speed.references([], {root.name})
    optical = digit_speed.analyze(root, labels, sources, classic_pair=True)
    require(not optical["calibration_only"] and not optical["exact_reference_latches"]
            and optical["origin_us"] == origin and optical["end_us"] == instruments["end_us"],
            "The speed reading must be independent and use the same timeline")
    require(origin == result["lifecycle_origin_us"] and origin + instruments["end_us"] == result["observation_end_us"]
            and len(instruments["commands"]) == 3 and not instruments["issues"]
            and not result["unassigned_spi_acks"], "Invalid shift evidence or clock")
    coverage = result["a1"]["coverage"]
    spans = result["a1"]["regions"]["gear"]["spans"]
    rows = []
    for pair, gear, motion, digit in zip(plan["records"], result["commands"], instruments["commands"],
                                         optical["commands"], strict=True):
        i, v, s = pair["command"], pair["vehicle"], pair["signal"]
        expected = dict(kmh=pair["target"]["speed_kmh"], rpm=pair["target"]["tach_rpm"])
        require(i == gear["command"] == motion["seq"] and motion["expected"] == expected
                and pair["instance"] == instruments["instance"] and pair["value"] == gear["value"]
                and motion["issued_us"] + origin == v["request_us"] and motion["kss_us"] is not None
                and motion["kss_us"] + origin == v["spi_us"] and motion["ack_us"] is not None
                and v["spi_us"] <= motion["ack_us"] + origin <= v["ack_seen_us"]
                and motion["status"] != "missing_or_inconsistent_kss"
                and gear["issue_us"] == s["issue_us"] and gear["spi_ack"]["first"]["us"] == s["spi_us"],
                f"Instrument evidence differs from paired shift {i}")
        block = motion["terminal"]
        require(digit["instance"] == pair["instance"] and digit["seq"] == i
                and digit["issued_us"] == motion["issued_us"] and digit["ack_us"] == motion["ack_us"]
                and digit["window_end_us"] == motion["window_end_us"], "Digital speed window mismatch")
        row = dict(command=i, gear=gear["value"], expected=expected, issue_span_us=pair["issue_span_us"],
                   spi_skew_us=pair["spi_skew_us"], terminal=block["status"], same_latches=False,
                   response=motion["status"], digital_transition=digit["status"], digital_same_latches=False)
        if block["stable"]:
            first, last = block["first"], block["last"]
            match = next((span for span in spans if span["value"] == gear["value"]
                          and span["first_latch"] <= first["latch"] <= last["latch"] <= span["last_latch"]), None)
            digital = next((span for span in digit["post_ack_classic_spans"] if span["kmh"] == expected["kmh"]
                            and span["first_latch"] <= first["latch"] <= last["latch"] <= span["last_latch"]), None)
            if digital:
                row.update(digital_same_latches=True, digit_span=digital)
            row.update(first_latch=first["latch"], last_latch=last["latch"], duration_us=block["duration_us"],
                       latches=block["latches"], max_error_deg=block["max_error_deg"],
                       same_latches=bool(match and match["first_us"] >= s["spi_us"]
                                         and first["us"] + origin >= match["first_us"]
                                         and last["us"] + origin <= match["last_us"]
                                         and last["latch"] - first["latch"] + 1 == block["latches"]))
        rows.append(row)
    observed = (all(row["same_latches"] for row in rows) and not instruments["unverified_latches"]
                and not coverage["missing_visible_latches"])
    return dict(observed=observed, digits_and_needles=observed and all(row["digital_same_latches"] for row in rows),
                commands=rows,
                instrument_response=instruments["passed"], tolerance_deg=instruments["tolerance_deg"],
                scope="Observed requires the exact gear pixels during each stable needle block. "
                      "digits_and_needles also requires the digital speed on every such latch. "
                      "instrument_response separately covers movement, including intermediate samples. "
                      "This measures simulated plateaus only.")


def analyze(directory, *, pixels=False, shift=False):
    try:
        result = audit(directory, shift=shift)
        if pixels or shift:
            result["a1"] = _regions(Path(directory), result, shift=shift)
        if shift:
            result["shift"] = _paired_terminals(Path(directory), result)
        return result
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, IndexError, AttributeError, OverflowError) as error:
        return dict(run=Path(directory).name, error=str(error), commands=[])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--pixels", action="store_true", help="Bind Classic RGB regions to verified DMA latches")
    parser.add_argument("--shift", action="store_true", help="Check gear and needle pixels on identical terminal latches")
    args = parser.parse_args()
    result = analyze(args.directory, pixels=args.pixels, shift=args.shift)
    print(json.dumps(result, indent=2, allow_nan=False))
    raise SystemExit(1 if "error" in result else 0)
