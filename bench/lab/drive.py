#!/usr/bin/env python3
"""Exercise the local viewer, an isolated KSS field or three paired urban plateaus."""
import argparse
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import struct
import time
import zlib

if __package__:
    from .bench import LAB_SIGNALS, LINUX, LIVE, RUNS, atomic, save
    from . import dials
    from .proof import angles_for
    from .vehicle import scenario, urban_shift_plan
else:
    from bench import LAB_SIGNALS, LINUX, LIVE, RUNS, atomic, save
    import dials
    from proof import angles_for
    from vehicle import scenario, urban_shift_plan


P57 = [(72, 0), (72, 2200), (118, 2200), (118, 3300), (0, 0)]
SCALE_KMH = (100, 118, 120, 122, 140, 160, 140, 120, 100, 0)
SCALE_RPM = (2000, 2200, 2250, 2500, 3300, 2200, 0)
CLASSIC_LIMITS = ((20, 1000), (80, 1500), (130, 3000), (200, 4000), (240, 5000), (280, 8000), (0, 0))
COMPACT = (*P57[:-1], (120, 3300), (130, 3300), (140, 3300), (118, 3300), (0, 0))
BUTTONS = ("view", "up", "down", "ok", "right", "left")
# One independent step and its return. These are isolated stimuli, not a road trip.
SIGNAL_STEPS = {"oil": ("°C", (82, 98, 82)), "gear": ("D", (3, 4, 3)),
                "range": ("0.1 km", (2573, 842, 2573))}
SIGNAL_ACK = re.compile(rb"KSS signal us=(\d+) virtual_ms=\d+ sample_ms=\d+ "
                        rb"mode=(\d+) value=(\d+) seq=(\d+) command=(\d+)\n")
INSTRUMENT_ACK = re.compile(rb"KSS instruments us=(\d+) virtual_ms=\d+ sample_ms=\d+ "
                            rb"speed=(\d+) rpm=(\d+) seq=(\d+) command=(\d+)\n")
SHIFT_LIMITS = dict(issue_span_us=250_000, spi_skew_us=1_000_000, timeout_us=5_000_000)
# Elapsed trip seconds, independent of host delay, dwell and latch pacing.
SAMPLE_SECONDS = {
    "B": (0, 35, 40, 45, 80, 90, 125),  # Through the next launch after the first stop.
    "C": (0, 36, 42, 48, 56, 60),      # Up to seventh gear, then hold the last command.
}
MODEL_UNITS = {
    "t_s": "s", "ignition": "boolean", "speed_kmh": "km/h", "tach_rpm": "rpm",
    "gear": "index", "clutch": "state", "ambient_c": "°C", "coolant_c": "°C",
    "oil_c": "°C", "fuel_l": "L", "range_km": "km",
    "instant_l_100km": "L/100 km", "mean_l_100km": "L/100 km",
}


def _shift_plan():
    """Select the three approved plateaus only. Never send open-clutch or launch samples."""
    trip = urban_shift_plan()
    reference = trip["static_reference"]
    if (trip["source"] != "SIMULATED" or trip["scenario"] != "urban-shift" or trip["selector"] != "D"
            or reference["run"] != "L115" or reference["speed_kmh"] != 0 or reference["tach_rpm"] != 0
            or reference["model_indices"] != [224, 258, 292] or reference["gears"] != [3, 4, 3]):
        raise ValueError("Unexpected urban shift reference")
    steps = []
    expected = ((112, 48, 2112, 3), (129, 64, 1990, 4), (146, 48, 2112, 3))
    for command, index in enumerate(reference["model_indices"], 1):
        state = trip["states"][index]
        t, speed, rpm, gear = (state[k] for k in ("t_s", "speed_kmh", "tach_rpm", "gear"))
        if (state["source"] != "SIMULATED" or state["ignition"] is not True or state["clutch"] != "engaged"
                or not all(type(v) is int for v in (speed, rpm, gear))
                or (t, speed, rpm, gear) != expected[command - 1]):
            raise ValueError("Unexpected urban shift plateau")
        steps.append(dict(command=command, value=gear, model_index=index, t_s=t,
                          target=dict(speed_kmh=speed, tach_rpm=rpm)))
    return dict(scenario="shift", source="SIMULATED", model=trip["scenario"], mode=LAB_SIGNALS["gear"],
                unit="D", limits=SHIFT_LIMITS.copy(), plan=steps,
                purpose="First paired SPI receipts only. HMI and A1 require separate checks.")


def _plan_report(name, key):
    report = dict(scenario=name, source="SIMULATED")
    if name in SAMPLE_SECONDS:
        trip = scenario(name, step_s=1)

        def sample(second):
            point = trip[second]
            # All selected moving points are above the model's launch slip range.
            return dict(point, clutch="engaged" if point["gear"] else "open")

        states = [sample(t) for t in SAMPLE_SECONDS[name]]
        report["simulation"] = dict(clock="elapsed", units=MODEL_UNITS, states=states,
                                    command_fields=["speed_kmh", "tach_rpm"])
        if name == "C":
            # A second model sample documents steady cruising. An unchanged
            # command would have no needle transition for proof.response.
            report["simulation"]["cruise_hold"] = sample(120)
        report["plan"] = [dict(speed_kmh=round(s["speed_kmh"]), tach_rpm=s["tach_rpm"])
                          for s in states]
    elif name == "shift":
        return _shift_plan()
    elif name in SIGNAL_STEPS:
        unit, values = SIGNAL_STEPS[name]
        report.update(mode=LAB_SIGNALS[name], unit=unit,
                      purpose="Isolated SW0088 input. SPI receipt alone cannot establish an HMI update.",
                      plan=[dict(command=i, value=v) for i, v in enumerate(values, 1)])
    elif name == "scale":
        report["purpose"] = "Static instrument scale check with independent speed and RPM inputs. No driveline model."
        report["plan"] = [dict(speed_kmh=v, tach_rpm=2200 if v else 0) for v in SCALE_KMH]
    elif name == "rpm":
        report["purpose"] = "Static tachometer check at 100 km/h, including both sides of 2200 rpm. No driveline model."
        report["plan"] = [dict(speed_kmh=100 if r else 0, tach_rpm=r) for r in SCALE_RPM]
    elif name == "limits":
        if key not in (None, "view"):
            raise ValueError("Classic scale measurements use independent inputs without wheel events")
        report["purpose"] = "Check Classic scale labels and both end stops. Independent inputs, no driveline model."
        report["plan"] = [dict(speed_kmh=v, tach_rpm=r) for v, r in CLASSIC_LIMITS]
    elif name == "E":
        report["plan"] = [dict(speed_kmh=0, tach_rpm=0, **extra) for extra in ({}, {"key": key}, {})]
    elif name == "scroll":
        if key not in ("down", "up"):
            raise ValueError("Scroll requires a vertical wheel direction")
        reverse = "up" if key == "down" else "down"
        report["purpose"] = "At rest, compare opposite J285 wheel steps with three no-key controls."
        report["plan"] = [dict(speed_kmh=0, tach_rpm=0, **({"key": k} if k else {}))
                          for k in (None, key, None, reverse, None)]
    elif name == "compact":
        if key != "view":
            raise ValueError("Compact instrument measurements require VIEW")
        # Send only independent instrument targets. Neither the gear nor a shift is inferred.
        neutral = dict(speed_kmh=0, tach_rpm=0)
        press = dict(neutral, key="view")
        targets = [dict(speed_kmh=v, tach_rpm=r) for v, r in COMPACT]
        report["purpose"] = "Measure original compact dials after VIEW and after returning to rest."
        report["plan"] = [neutral, press, neutral, *targets, press, neutral]
    elif name in ("P57", "step"):
        pairs = P57 if name == "P57" else [(118, 3300), (0, 0)]
        report["plan"] = [dict(speed_kmh=v, tach_rpm=r) for v, r in pairs]
    else:
        raise ValueError(f"Unknown driving scenario: {name}")
    return report


def plan(name, key):
    """Return only the commands checked against the viewer log by proof.analyze."""
    return _plan_report(name, key)["plan"]


def request(payload=None):
    conn = http.client.HTTPConnection("127.0.0.1", 3857, timeout=4)
    try:
        body = json.dumps(payload) if payload else None
        conn.request("POST" if body else "GET", "/x86/vehicle", body,
                     {"Content-Type": "application/json", "Origin": "http://127.0.0.1:3857",
                      "X-MMI-Control": "vehicle"})
        response = conn.getresponse()
        data = response.read(2048)
        if response.status != (202 if body else 200):
            raise RuntimeError(f"Viewer HTTP {response.status}")
        return int(response.getheader("X-Vehicle-Seq")) if body else json.loads(data)
    finally:
        conn.close()


def now_us():
    return time.monotonic_ns() // 1000


def signal_step(root, mode, step, deadline, active):
    """Write a private sample atomically and wait for its own SPI acknowledgement."""
    data = struct.pack("<IHH", step["command"], mode, step["value"])
    with (root / "qemu.log").open("rb") as stream:
        stream.seek(0, os.SEEK_END)
        active()
        atomic(root / "signals.bin", data)
        while now_us() < deadline:
            active()
            offset = stream.tell()
            line = stream.readline()
            if not line.endswith(b"\n"):
                stream.seek(offset)
                time.sleep(.05)
                continue
            if not line.startswith(b"KSS signal "):
                continue
            match = SIGNAL_ACK.fullmatch(line)
            if not match:
                raise ValueError("Malformed SPI receipt")
            stamp, signal, value, seq, command = map(int, match.groups())
            if command < step["command"]:
                continue  # An earlier level was already in flight.
            seen = now_us()
            if ((signal, command, value) != (mode, step["command"], step["value"])
                    or not step["issue_us"] <= stamp <= seen <= deadline or seq > 255
                    or (root / "signals.bin").read_bytes() != data):
                raise ValueError("Unexpected SPI receipt or concurrent signal writer")
            step.update(ack_seen_us=seen, spi_us=stamp, spi_seq=seq)
            return
    raise TimeoutError("Unacknowledged KSS signal")


def _shift_wire(stream, item, previous):
    """Keep the first receipt per channel, including a late one. Refreshes cannot repair skew."""
    end = os.fstat(stream.fileno()).st_size
    while stream.tell() < end:
        offset = stream.tell()
        line = stream.readline()
        if not line.endswith(b"\n"):
            stream.seek(offset)
            break
        if line.startswith(b"KSS instruments "):
            name, match = "vehicle", INSTRUMENT_ACK.fullmatch(line)
        elif line.startswith(b"KSS signal "):
            name, match = "signal", SIGNAL_ACK.fullmatch(line)
        elif line.startswith(b"KSS wheel "):
            raise RuntimeError("Unexpected wheel input during a paired shift")
        else:
            continue
        if not match:
            raise ValueError(f"Malformed {name} SPI receipt")
        stamp, a, b, seq, command = map(int, match.groups())
        part = item[name]
        # A previous level can still be in flight, but never after the new level.
        old = command == item["command"] - 1 and "spi_us" not in part
        source = previous if old else item
        if name == "vehicle":
            target = source["target"] if source else dict(speed_kmh=0, tach_rpm=0)
            expected = (target["speed_kmh"], target["tach_rpm"])
        else:
            expected = (LAB_SIGNALS["gear"], source["value"]) if source else None
        seen = now_us()
        earliest = part.get("request_us", part.get("issue_us"))
        if (seq > 255 or (a, b) != expected or stamp > seen or stamp < part.get("spi_us", 0)
                or not old and (command != item["command"] or earliest is None or stamp < earliest)):
            raise ValueError(f"Unexpected {name} SPI receipt during shift {item['command']}")
        if old or "spi_us" in part:
            continue
        part.update(spi_us=stamp, spi_seq=seq, spi_seen_us=seen)
        if name == "signal":
            part["ack_seen_us"] = seen


def _gear_packet(step):
    return struct.pack("<IHH", step["command"], LAB_SIGNALS["gear"], step["value"])


def _shift_step(root, item, previous, active):
    """One writer, one attempt per channel, no rollback of an uncertain delivery."""
    command = item["command"]
    vehicle, signal = item["vehicle"], item["signal"]
    path = root / "signals.bin"
    expected = previous["target"] if previous else dict(speed_kmh=0, tach_rpm=0)
    state = request()
    if (not state or state["seq"] != command - 1 or "pending" in state or "key" in state
            or not re.fullmatch(r"[a-f0-9]{32}", state["instance"])
            or (previous and state["instance"] != previous["instance"])
            or any(state.get(k) != v for k, v in expected.items())):
        raise RuntimeError("Unready or conflicting vehicle state before shift")
    item["instance"] = state["instance"]
    if not previous and any(os.path.lexists(root / f) for f in ("vehicle.bin", "vehicle.ack")):
        raise RuntimeError("Paired shifts need an unused instrument and gear session")

    def unchanged():
        if ((previous and path.read_bytes() != _gear_packet(previous))
                or (not previous and os.path.lexists(path))):
            raise RuntimeError("The previous gear sample changed")

    with (root / "qemu.log").open("rb") as stream:
        stream.seek(0, os.SEEK_END)
        active()
        unchanged()
        vehicle["issue_us"] = now_us()
        item["deadline_us"] = vehicle["issue_us"] + SHIFT_LIMITS["timeout_us"]
        item["seq"] = request(dict(instance=item["instance"], seq=command - 1, **item["target"]))
        vehicle["return_us"] = now_us()
        if item["seq"] != command:
            raise RuntimeError("Unexpected paired vehicle sequence")
        active()
        issued = json.loads((LIVE / "vehicle-request.json").read_bytes())
        vehicle["request_us"] = issued["host_us"]
        if (issued != dict(instance=item["instance"], seq=command, host_us=issued["host_us"], **item["target"])
                or not vehicle["issue_us"] <= issued["host_us"] <= vehicle["return_us"]):
            raise RuntimeError("Vehicle request does not match this shift")

        # Bound actual publication skew conservatively by the outer host timestamps.
        unchanged()
        start = now_us()
        if start - vehicle["issue_us"] <= SHIFT_LIMITS["issue_span_us"]:
            signal["issue_us"] = start
            atomic(path, _gear_packet(item))
            signal["return_us"] = now_us()
        item["issue_span_us"] = signal.get("return_us", start) - vehicle["issue_us"]
        while True:
            active()
            _shift_wire(stream, item, previous)
            state = request()
            seen = now_us()
            if (not state or state["instance"] != item["instance"] or "key" in state
                    or state["seq"] not in (command - 1, command) or state.get("expired")):
                raise RuntimeError("Vehicle session lost or another operator intervened")
            if state["seq"] == command:
                if "pending" in state or any(state.get(k) != v for k, v in item["target"].items()):
                    raise RuntimeError("Mismatched paired vehicle acknowledgement")
                vehicle.setdefault("ack_seen_us", seen)
            elif (state.get("pending") != command or "ack_seen_us" in vehicle
                  or any(state.get(k) != v for k, v in expected.items())):
                raise RuntimeError("Paired vehicle request changed")
            if "return_us" in signal and path.read_bytes() != _gear_packet(item):
                raise RuntimeError("Gear sample changed during paired acknowledgement")
            if "ack_seen_us" in vehicle and "spi_us" in vehicle and (
                    "spi_us" in signal or "issue_us" not in signal):
                break
            if seen >= item["deadline_us"]:
                raise TimeoutError("Missing paired acknowledgement")
            time.sleep(.05)
        active()
        if (item["issue_span_us"] > SHIFT_LIMITS["issue_span_us"]
                or abs(vehicle["spi_us"] - signal["spi_us"]) > SHIFT_LIMITS["spi_skew_us"]
                or seen > item["deadline_us"] or vehicle["spi_us"] > vehicle["ack_seen_us"]):
            raise TimeoutError("Paired shift outside host timing limits")
        if json.loads((LIVE / "vehicle-request.json").read_bytes()) != issued:
            raise RuntimeError("Vehicle input changed during paired acknowledgement")
        item["status"] = "paired"


def _shift_result(item):
    """Keep observed delivery distinct from issue attempts and synchronization."""
    parts = ("vehicle", "signal")
    item["issued"] = [p for p in parts if "return_us" in item[p]]
    item["spi_confirmed"] = [p for p in parts if "spi_us" in item[p]]
    confirmed = [p for p in parts if "spi_us" in item[p] or "ack_seen_us" in item[p]]
    item["delivery"] = ("none_observed", "partial", "both")[len(confirmed)]
    if len(item["spi_confirmed"]) == 2:
        item["spi_skew_us"] = abs(item["vehicle"]["spi_us"] - item["signal"]["spi_us"])
    if (item.get("issue_span_us", 0) > SHIFT_LIMITS["issue_span_us"]
            or item.get("spi_skew_us", 0) > SHIFT_LIMITS["spi_skew_us"]):
        item["status"] = "out_of_sync"


def confirm_pair(root, meta, crc, earliest):
    """Wait for two successive DMA-proven latches before issuing another command."""
    proofs = {}
    recent = []
    with (root / "qemu.log").open("rb") as stream:
        stream.seek(max(0, os.fstat(stream.fileno()).st_size - (1 << 20)))
        for line in stream:
            if not line.startswith((b"APL proof ", b"APL present ")) or not line.endswith(b"\n"):
                continue
            row = dict(re.findall(rb"(\w+)=([\da-f/]+)\b", line))
            key = row[b"tick"], row[b"frame"]
            if line.startswith(b"APL proof "):
                proofs[key] = row if key not in proofs else None
            elif int(key[1]) <= meta["frame"] and int(row[b"us"]) <= meta["monotonic_us"]:
                recent.append((row, proofs.get(key)))
    if len(recent) < 2:
        return None
    pair = []
    for row, proof in recent[-2:]:
        if not (proof and proof[b"dma"] == b"1350/1350" and proof[b"target"] == proof[b"scan"]
                and int(proof[b"scan"], 16) == crc and proof[b"ggtt"] == row[b"live"]
                and 0 < int(proof[b"draws"]) <= int(row[b"draws"]) and int(row[b"different"]) > 0
                and int(row[b"us"]) > earliest and meta["monotonic_us"] - int(row[b"us"]) <= 2500000
                and all(x[b"resets"] == x[b"pending"] == b"0" for x in (proof, row))):
            return None
        pair.append(dict(latch=int(row[b"latch"]), us=int(row[b"us"]), crc32=crc))
    if pair[1]["latch"] != pair[0]["latch"] + 1 or pair[1]["us"] <= pair[0]["us"]:
        return None
    return pair


def observe(root, target, earliest):
    """Only a pacing hint. The closed-run latch and CRC audit judges the command."""
    try:
        meta = json.loads((LIVE / "current.json").read_bytes())
        stamp = meta["monotonic_us"]
        if not (meta["plane"] == "A1" and earliest <= stamp and 0 <= now_us() - stamp <= 2500000):
            return None
        raw = (LIVE / "current.bgrx").read_bytes()
        if hashlib.sha256(raw).hexdigest() != meta["sha256"]:
            return None
        values = dials.read(raw)
        if not all(values.values()):
            return None
        expected = angles_for(target["speed_kmh"], target["tach_rpm"])
        if (all(abs(values[k]["angle"] - angle) <= .5 for k, angle in expected.items())
                and all(s["verified"] for s in dials.scales(raw).values())):
            pair = confirm_pair(root, meta, zlib.crc32(raw), earliest)
            if pair:
                return dict(meta=meta, values=values, pair=pair)
    except (OSError, KeyError, ValueError):
        pass
    return None


def scroll_ready(root, target, earliest, active):
    """Gate the gesture on a fresh Classic pair at rest. The archive checks the actual page."""
    limit = now_us() + 5_000_000
    while now_us() < limit:
        active()
        match = observe(root, target, earliest)
        if match and 0 <= now_us() - match["pair"][0]["us"] <= 2_500_000:
            return match["pair"]
        time.sleep(.25)
    raise TimeoutError("No current pair of DMA-verified Classic latches at rest")


def drive(args):
    directory = RUNS / args.run
    # One immutable inode for every drive scenario, including isolated signals.
    with (directory / "experiment.json").open("rb") as manifest:
        fcntl.flock(manifest, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _drive(args, directory, json.load(manifest))


def _drive(args, directory, config):
    if config["args"]["input"] != "True":
        raise ValueError("This run has no vehicle input")
    owner = json.loads((LINUX / "active.json").read_bytes())
    if owner["run"] != args.run:
        raise ValueError("Different active run")
    shift = args.scenario == "shift"
    signal_plan = args.scenario in SIGNAL_STEPS
    if signal_plan or shift:
        root = Path(owner["root"])
        field = "gear" if shift else args.scenario
        if (config["args"].get("lab_signal") != field or owner["profile"] != config["args"]["profile"]
                or "-scan-signals-" not in owner["profile"] or root.parent != directory
                or not root.name.startswith("vm-") or root.resolve() != root
                or root.stat().st_uid != os.geteuid() or root.stat().st_mode & 0o077
                or os.path.lexists(root / "signals.bin") or any(os.path.lexists(directory / f) for f in
                    ("scenario.json", "signal-plan.json", "shift-plan.json"))):
            raise ValueError("Expected an unused matching private KSS session")
        if shift and (config["args"]["name"] != args.run or config["utc"] != owner["utc"]
                      or int(config["args"]["instrument_ms"]) < 1000 or args.pace or args.key is not None
                      or not 30 <= args.dwell <= 600 or not 5 <= args.delay <= 600):
            raise ValueError("Invalid paired shift session or timing")
    elif config["args"].get("lab_signal") in LAB_SIGNALS:
        raise ValueError("A KSS trial cannot also drive the instruments")
    path = directory / ("shift-plan.json" if shift else "signal-plan.json" if signal_plan else "scenario.json")
    records = []
    report = _plan_report(args.scenario, args.key)
    steps = report["plan"]
    report.update(run=args.run, parameters=vars(args), records=records,
                  clock="CLOCK_MONOTONIC", status="started")
    with path.open("x") as out:
        json.dump(report, out)

    def active():
        if json.loads((LINUX / "active.json").read_bytes()) != owner:
            raise RuntimeError("Experiment changed")

    try:
        deadline = now_us() + 700000000
        while not (directory / "x86.json").exists():
            active()
            if now_us() >= deadline:
                raise TimeoutError("No x86 host origin")
            time.sleep(.2)
        origin = json.loads((directory / "x86.json").read_bytes())["host_us"]
        report["origin_us"] = origin
        instance, seq = None, 0
        due = origin + round(args.delay * 1e6)
        for target in steps:
            while now_us() < due:
                active()
                time.sleep(min(.25, max(0, due - now_us()) / 1e6))
            active()
            if shift:
                previous = records[-1] if records else None
                item = dict(target, due_us=due, vehicle={}, signal={}, status="incomplete")
                records.append(item)
                save(path, report)
                try:
                    _shift_step(root, item, previous, active)
                finally:
                    _shift_result(item)
                    save(path, report)
                due = item["vehicle"]["issue_us"] + round(args.dwell * 1e6)
                print("shift", item["command"], "first SPI skew us", item["spi_skew_us"], flush=True)
                continue
            if signal_plan:
                item = dict(target, due_us=due, issue_us=now_us())
                due = item["issue_us"] + round(args.dwell * 1e6)
                records.append(item)
                save(path, report)
                signal_step(root, report["mode"], item, due, active)
                save(path, report)
                print(args.scenario, item["command"], item["value"], "SPI", item["spi_seq"], flush=True)
                continue
            if args.scenario == "scroll":
                earliest = records[-1]["ack_seen_us"] if records else origin
                prior = scroll_ready(Path(owner["root"]), target, earliest, active)
                active()
            state = request()
            if not state or state.get("pending") or state["seq"] != seq:
                raise RuntimeError("Unready or concurrent operator")
            if instance is None:
                instance = state["instance"]
            if instance != state["instance"]:
                raise RuntimeError("Vehicle instance changed")
            item = dict(due_us=due, issue_us=now_us(), target=target, instance=instance)
            if args.scenario == "scroll":
                if item["issue_us"] - prior[0]["us"] > 2_500_000:
                    raise TimeoutError("Classic baseline expired while checking viewer state")
                item["prior_pair"] = prior
            seq = request(dict(instance=instance, seq=seq, **target))
            item["seq"] = seq
            records.append(item)
            save(path, report)
            deadline = item["issue_us"] + round(args.dwell * 1e6)
            while True:
                active()
                state = request()
                if state and (instance != state["instance"] or state["seq"] > seq):
                    raise RuntimeError("Concurrent operator or vehicle restart")
                if state and state["seq"] == seq:
                    if any(state.get(k) != v for k, v in target.items()):
                        raise RuntimeError("SPI acknowledgement differs from requested values")
                    item["ack_seen_us"] = now_us()
                    save(path, report)
                    break
                if now_us() >= deadline:
                    raise TimeoutError("Unacknowledged input")
                time.sleep(.1)
            due = max(deadline, item["ack_seen_us"] + 5_000_000) if args.scenario == "scroll" else deadline
            if args.pace and args.scenario not in ("E", "compact", "scroll"):
                while now_us() < deadline:
                    active()
                    match = observe(Path(owner["root"]), target, item["ack_seen_us"])
                    if match:
                        item["visual_hint"] = match
                        due = now_us() + 2500000
                        break
                    time.sleep(.35)
                else:
                    raise TimeoutError("No matching pair of A1 latches before the next command")
                save(path, report)
            print(seq, target, "ack", round((item["ack_seen_us"]-item["issue_us"])/1e6, 3),
                  "visual_hint", bool(item.get("visual_hint")), flush=True)
        report["status"] = "delivered"
    except BaseException as exc:
        report.update(status="interrupted", error=str(exc))
        raise
    finally:
        report["finished_us"] = now_us()
        save(path, report)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("run", nargs="?")
    mode.add_argument("--plan-only", action="store_true", help="Print the offline JSON plan without a run or viewer")
    parser.add_argument("--scenario", choices=["step", "P57", "B", "C", "E", "scale", "rpm", "limits", "compact",
                                             "scroll", "shift", *SIGNAL_STEPS],
                        required=True, help="Shift pairs three instrument targets with --lab-signal gear")
    parser.add_argument("--key", choices=BUTTONS, help="Scroll starts down by default. Other scenarios default to VIEW.")
    parser.add_argument("--delay", type=float, help="Host seconds before first command (shift 90, scroll 110, others 50)")
    parser.add_argument("--dwell", type=float, help="Seconds between commands (shift 40, scroll 30, others 45)")
    parser.add_argument("--pace", action="store_true", help="Advance 2.5 s after two matching A1 latches")
    args = parser.parse_args()
    scroll = args.scenario == "scroll"
    shift = args.scenario == "shift"
    if args.key is None and not shift:
        args.key = "down" if scroll else "view"
    if args.delay is None:
        args.delay = 90 if shift else 110 if scroll else 50
    if args.dwell is None:
        args.dwell = 40 if shift else 30 if scroll else 45
    if shift and (args.key is not None or args.pace or not 30 <= args.dwell <= 600 or not 5 <= args.delay <= 600):
        parser.error("Use shift without steering or pacing, delay 5..600 s and dwell 30..600 s")
    if scroll and (args.key not in ("up", "down") or args.pace or not 30 <= args.dwell <= 600):
        parser.error("Use --key up or down, no pacing and dwell 30..600 s for scroll")
    if args.scenario in SIGNAL_STEPS and (args.pace or args.key != "view"):
        parser.error("KSS signal trials use fixed dwell without steering input")
    if args.scenario == "compact" and (args.key != "view" or args.pace or args.dwell < 25):
        parser.error("Use --key view, no pacing and dwell >=25s for compact")
    if args.scenario == "limits" and (args.key != "view" or args.pace):
        parser.error("Use fixed dwell and no wheel input for limits")
    if args.plan_only:
        print(json.dumps(_plan_report(args.scenario, args.key), allow_nan=False))
        raise SystemExit
    del args.plan_only
    if not re.fullmatch(r"L\d{3,5}", args.run) or not (5 <= args.delay <= 600 and 4 <= args.dwell <= 600):
        parser.error("Use a valid run ID, a 5..600 s delay and a 4..600 s dwell")
    os.umask(0o077)
    drive(args)
