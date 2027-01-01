"""Measure an archived x86 run with a single pass over each qemu.log.

A1 virtual duration is interpolated between recorded clock pairs. LAB_IPU
brackets the 19.2 MHz read after raster loading. Older runs use CSI virtual_ms.
LAB_CLOCK alone tests TSC stability. Scaled runs need an independent D1
reference with the same x86 identity for a full PASS.
"""
import argparse
from bisect import bisect_left
from collections import Counter
from itertools import pairwise
import json
from pathlib import Path
import re
from typing import NamedTuple


NS = 1_000_000_000
MS = 1_000_000
PPM = 1_000_000
CSI_HZ = 19_200_000
SCAN_HZ = 60
# Allow for ms truncation plus scheduling between adjacent device reads.
LIMITS = dict(min_samples=3, min_virtual_s=1, rate_ppm=1000, read_slack_ms=2,
              max_tsc_bracket_ns=100_000, scan_periods=2)


class Sample(NamedTuple):
    host: int  # CLOCK_MONOTONIC, ns
    virtual: int  # QEMU_CLOCK_VIRTUAL, ns
    counter: int = 0
    width: int = 0  # LAB_CLOCK or LAB_IPU v2 - v1, ns

    @property
    def v1(self):
        return self.virtual - self.width // 2

    @property
    def v2(self):
        return self.v1 + self.width


class Present(NamedTuple):
    host: int
    tick: int
    frame: int
    latch: int
    visible: bool
    verified: bool


def number(row, key):
    value = row[key]
    if not value.isdigit() or len(value) > 20:
        raise ValueError(key)
    return int(value)


def verified(row, proof):
    """Same A1 DMA and draw checks as lab/analyze.py. No raster files needed."""
    return bool(proof and proof[b"dma"] == b"1350/1350" and proof[b"target"] == proof[b"scan"]
                and proof[b"ggtt"] == row[b"live"]
                and 0 < number(proof, b"draws") <= number(row, b"draws")
                and all(p[b"pending"] == p[b"resets"] == b"0" for p in (proof, row)))


def ipu_reading(line):
    match = re.fullmatch(rb"LAB_IPU frame=(\d{1,10}) seq=(\d{1,10}) stamp=(\d{1,20}) "
                         rb"host_us=(\d{1,20}) v1_ns=(\d{1,19}) v2_ns=(\d{1,19})\r?\n?", line)
    if not match:
        raise ValueError("Invalid IPU reading")
    frame, seq, stamp, host, v1, v2 = map(int, match.groups())
    if max(frame, seq) >= 2**32 or max(stamp, host) >= 2**64 or not v1 <= v2 < 2**63:
        raise ValueError("Invalid IPU counters or bracket")
    return frame, seq, Sample(host * 1000, (v1 + v2) // 2, stamp, v2 - v1)


def ipu_pair(reading, row, start, previous, issues):
    frame, seq, sample = reading
    if (frame, seq, sample.counter) != (number(row, b"frame"), number(row, b"seq"), start.counter):
        issues["ipu_frame_mismatch"] += 1
    if sample.host < start.host or sample.v1 < start.virtual:
        issues["ipu_before_raster"] += 1
    if previous:
        last_frame, last_seq, last, last_start = previous
        if (frame != last_frame + 1 or seq <= last_seq or sample.counter <= last.counter
                or start.host <= last_start.host or start.host < last.host
                or start.virtual // MS < last.v2 // MS or sample.v1 < last.v2):
            issues["ipu_invalid_order"] += 1
    # ipu_tsc() truncates the virtual clock to us before converting to ticks.
    us = (sample.counter * 5 + 95) // 96
    if us * 96 // 5 != sample.counter or not sample.v1 // 1000 <= us <= sample.v2 // 1000:
        issues["ipu_stamp_outside_bracket"] += 1


def read_log(path):
    clocks = {key: [] for key in ("kss", "csi", "tsc")}
    divisors, presents, proofs = set(), [], {}
    scan, issues = {}, Counter()
    pending = previous = None
    raster = []
    prefixes = {b"KSS instruments ": "kss", b"APL CSI frame=": "csi", b"LAB_CLOCK ": "tsc", b"LAB_IPU": "ipu",
                b"APL proof ": "proof", b"APL present ": "present", b"APL scan ticks=": "scan"}
    tags = tuple(prefixes)
    with path.open("rb") as stream:
        for line in stream:
            if not line.startswith(tags):
                continue
            try:
                if line.startswith(b"LAB_IPU"):
                    if pending is not None:
                        issues["ipu_unmatched"] += 1
                    pending = ipu_reading(line)
                    continue
                fields = [field.split(b"=", 1) for field in line.split() if b"=" in field]
                row = dict(fields)
                if len(row) != len(fields) and line.startswith((b"LAB_CLOCK", b"APL CSI")):
                    raise ValueError("Duplicate counter fields")
                if line.startswith(b"KSS"):
                    clocks["kss"].append(Sample(number(row, b"us") * 1000, number(row, b"virtual_ms") * MS))
                elif line.startswith(b"APL CSI"):
                    # The IPU calls its 19.2 MHz device counter "tsc". It is not x86 RDTSC.
                    start = Sample(number(row, b"host_us") * 1000, number(row, b"virtual_ms") * MS,
                                   number(row, b"tsc"))
                    if pending is None:
                        clocks["csi"].append(start)
                    else:
                        ipu_pair(pending, row, start, previous, issues)
                        sample = pending[2]
                        raster.append(((sample.host - start.host) // 1000, sample.v1 - start.virtual,
                                       sample.v2 - start.virtual))
                        clocks["csi"].append(sample)
                        previous, pending = (*pending, start), None
                elif line.startswith(b"LAB_CLOCK"):
                    v1, v2 = number(row, b"v1_ns"), number(row, b"v2_ns")
                    if v2 < v1:
                        raise ValueError("Reversed TSC bracket")
                    divisors.add(number(row, b"divisor"))
                    clocks["tsc"].append(Sample(number(row, b"host_ns"), (v1 + v2) // 2,
                                                number(row, b"tsc"), v2 - v1))
                elif line.startswith(b"APL scan"):
                    current = {k.decode(): number(row, k) for k in
                               (b"ticks", b"missed", b"latches", b"vblank", b"changes", b"vmerged")
                               if k in row}
                    if ("missed" not in current or current["ticks"] <= scan.get("ticks", -1)
                            or any(current[k] < scan[k] for k in current.keys() & scan.keys())):
                        issues["invalid_scan_counters"] += 1
                    scan = current
                    if presents and presents[-1].tick == scan["ticks"]:
                        p = presents[-1]
                        if p.frame != p.tick + scan.get("missed", 0) or scan.get("latches", p.latch) != p.latch:
                            issues["scan_latch_mismatch"] += 1
                else:
                    key = number(row, b"tick"), number(row, b"frame")
                    if line.startswith(b"APL proof"):
                        if key in proofs:
                            issues["duplicate_proof"] += 1
                        proofs[key] = row
                    else:
                        visible = number(row, b"different") > 0
                        presents.append(Present(number(row, b"us") * 1000, *key, number(row, b"latch"),
                                                visible, visible and verified(row, proofs.pop(key, None))))
            except (KeyError, ValueError):
                name = next(name for tag, name in prefixes.items() if line.startswith(tag))
                issues[f"malformed_{name}"] += 1
    if pending is not None:
        issues["ipu_unmatched"] += 1
    if raster and len(raster) != len(clocks["csi"]):
        issues["ipu_missing"] += len(clocks["csi"]) - len(raster)
    return clocks, divisors, presents, scan, issues, raster


def drift(points):
    """Check all spans in one pass, including excursions that later cancel.

    Each point gives expected and measured elapsed ns and a read uncertainty.
    For either allowed slope, only the worst previous offset can increase the
    violation. Account for the uncertainty at both ends of each interval.
    """
    tolerance = LIMITS["rate_ppm"] / PPM
    lowest, highest = float("inf"), -float("inf")
    previous = None
    distinct = excess = flat = start = low = high = 0
    for expected, observed, radius in points:
        phase = observed - expected
        low, high = min(low, phase), max(high, phase)
        fast, slow = phase - expected * tolerance, phase + expected * tolerance
        excess = max(excess, fast - radius - lowest, highest - slow - radius)
        lowest, highest = min(lowest, fast + radius), max(highest, slow - radius)
        if observed != previous:
            distinct += 1
            start, previous = expected, observed
        flat = max(flat, expected - start)
    return dict(phase_range_ms=(high - low) / MS, max_excess_ns=excess,
                distinct=distinct, longest_flat_ms=flat / MS)


def counter_rates(samples, out, csi, bracketed, divisor):
    """Test the IPU specification or the stability of the measured TSC slope."""
    first, last = samples[0], samples[-1]
    if any(b.counter < a.counter for a, b in pairwise(samples)):
        return "INVALID"
    ticks = last.counter - first.counter
    elapsed = last.virtual - first.virtual
    hz = ticks * NS / elapsed
    out.update(counter_delta=ticks, hz_virtual=hz, hz_host=ticks / out["host_s"])
    if csi:
        out.update(expected_hz_virtual=CSI_HZ, counter_error_ppm=(hz / CSI_HZ - 1) * PPM)
    if bracketed:
        # The counter could have been read anywhere inside either endpoint bracket.
        if last.v1 <= first.v2:
            return "DISTURBED"
        out["hz_virtual_bounds"] = [ticks * NS / (last.v2 - first.v1),
                                    ticks * NS / (last.v1 - first.v2)]
        if not csi:
            # LAB_CLOCK records host_ns just before v1. The last read can
            # lengthen the span and the first can shorten it, in host units.
            host = last.host - first.host
            if host <= first.width * divisor:
                return "DISTURBED"
            out["hz_host_bounds"] = [ticks * NS / (host + last.width * divisor),
                                     ticks * NS / (host - first.width * divisor)]
    if not ticks:
        return "SUSPENDED"
    reference = CSI_HZ if csi else hz
    # IPU truncation can lose up to one us and one tick across a span.
    quantization = (1000 + NS / CSI_HZ) / 2 if csi else 0
    check = drift((s.virtual - first.virtual, (s.counter - first.counter) * NS / reference,
                   (s.width + 1) / 2 + quantization if bracketed else LIMITS["read_slack_ms"] * MS / 2)
                  for s in samples)
    out["counter_drift"] = check
    if check["longest_flat_ms"] > LIMITS["read_slack_ms"]:
        return "SUSPENDED"
    if check["distinct"] < LIMITS["min_samples"]:
        return "INSUFFICIENT"
    if check["max_excess_ns"] > 0 or abs(out.get("counter_error_ppm", 0)) > LIMITS["rate_ppm"]:
        return "FAIL"
    return "PASS"


def measure_clock(name, samples, divisor, ipu=False):
    out = dict(samples=len(samples), status="INSUFFICIENT" if samples else "MISSING")
    bracketed = name == "tsc" or ipu
    if bracketed:
        out["max_bracket_ns"] = max((s.width for s in samples), default=None)
    if name == "tsc":
        out["reference"] = "measured TSC slope only"
    if name == "csi":
        out["reference"] = "IPU device counter"
        out["time_source"] = "LAB_IPU" if bracketed else "APL CSI virtual_ms"
    if len(samples) < 2:
        return out
    if any(b.host <= a.host or b.virtual < a.virtual for a, b in pairwise(samples)):
        return dict(out, status="INVALID")
    host = samples[-1].host - samples[0].host
    virtual = samples[-1].virtual - samples[0].virtual
    # Subtract integer timestamps before converting to seconds. Origins differ.
    check = drift(((s.host - samples[0].host) / divisor, s.virtual - samples[0].virtual,
                   LIMITS["read_slack_ms"] * MS / 2) for s in samples)
    out.update(host_s=host / NS, virtual_s=virtual / NS, virtual_per_host=virtual / host,
               rate_error_ppm=(virtual * divisor / host - 1) * PPM, virtual_drift=check)
    if check["longest_flat_ms"] > LIMITS["read_slack_ms"]:
        return dict(out, status="SUSPENDED")
    if not virtual:
        return out
    if bracketed and out["max_bracket_ns"] > LIMITS["max_tsc_bracket_ns"]:
        return dict(out, status="DISTURBED")
    if name != "kss":
        out["counter_status"] = counter_rates(samples, out, name == "csi", bracketed, divisor)
    if check["distinct"] < LIMITS["min_samples"] or virtual < LIMITS["min_virtual_s"] * NS:
        if out.get("counter_status") == "PASS":
            out["counter_status"] = "INSUFFICIENT"
        return out
    if abs(out["rate_error_ppm"]) > LIMITS["rate_ppm"]:
        out["status"] = "FAIL"
    elif check["max_excess_ns"] > 0:
        out["status"] = "DISTURBED"
    else:
        out["status"] = out.get("counter_status", "PASS")
    return out


def interpolate(samples, host):
    """Caller checks coverage and monotonicity. Do not extrapolate."""
    index = bisect_left(samples, host, key=lambda s: s.host)
    b = samples[index]
    if b.host == host:
        return b.virtual
    a = samples[index - 1]
    return a.virtual + (host - a.host) * (b.virtual - a.virtual) // (b.host - a.host)


def display(presents, scan, clocks, results):
    visible = [p for p in presents if p.visible]
    out = dict(status="INSUFFICIENT" if presents else "MISSING", latches=len(presents),
               visible=len(visible), verified=sum(p.verified for p in visible), scan_last=scan,
               fps_host=None, fps_virtual=None, expected_periods_hz_virtual=SCAN_HZ)
    if any(b.host <= a.host or b.tick <= a.tick or b.frame <= a.frame or b.latch != a.latch + 1
           for a, b in pairwise(presents)):
        return dict(out, status="INVALID")
    if len(visible) < 2:
        return out
    first, last = visible[0], visible[-1]
    seconds = (last.host - first.host) / NS
    ticks, periods = last.tick - first.tick, last.frame - first.frame
    out.update(host_s=seconds, fps_host=(len(visible) - 1) / seconds, ticks=ticks,
               missed=periods - ticks, scan_hz_host=ticks / seconds, periods_hz_host=periods / seconds)
    if periods < ticks or (scan and (scan.get("ticks", 0) < presents[-1].tick
                                     or scan.get("missed", 0) < last.frame - last.tick
                                     or scan.get("latches") != presents[-1].latch)):
        return dict(out, status="INVALID")
    for name in ("csi", "kss", "tsc"):
        samples = clocks[name]
        if (results[name]["status"] == "PASS"
                and samples[0].host <= first.host and last.host <= samples[-1].host):
            duration = (interpolate(samples, last.host) - interpolate(samples, first.host)) / NS
            if duration <= 0:
                return dict(out, status="SUSPENDED")
            out.update(virtual_s=duration, virtual_interpolation=name, fps_virtual=(len(visible) - 1) / duration,
                       scan_hz_virtual=ticks / duration, periods_hz_virtual=periods / duration)
            if (scan and duration >= LIMITS["min_virtual_s"] and len(visible) >= LIMITS["min_samples"]
                    and out["verified"] == len(visible)):
                out["status"] = "PASS" if abs(periods - SCAN_HZ * duration) <= LIMITS["scan_periods"] else "FAIL"
            break
    return out


def read_run(directory):
    path = directory / "experiment.json"
    metadata = json.loads(path.read_bytes()) if path.exists() else {}
    if not isinstance(metadata, dict) or not isinstance(metadata.get("args", {}), dict):
        raise ValueError("Invalid experiment metadata")
    args = metadata.get("args", {})
    value = args.get("clock_divisor", 1)
    if str(value) not in ("1", "2", "4"):
        raise ValueError("Expected args.clock_divisor of 1, 2 or 4")
    divisor = int(value)
    context = {k: args[k] for k in ("accel", "cpu", "profile", "observer", "boot_trace",
                                     "loader_monitor", "timing", "instrument_ms", "csi") if k in args}
    out = dict(run=directory.name, clock_divisor=divisor, legacy_default="clock_divisor" not in args,
               expected_virtual_per_host=1 / divisor, limits=LIMITS, context=context,
               machine=metadata.get("machine"))
    clocks, divisors, presents, scan, issues, raster = read_log(directory / "qemu.log")
    invalid_ipu = issues["malformed_ipu"] or any(k.startswith("ipu_") for k in issues)
    for name, samples in clocks.items():
        if name == "csi" and (invalid_ipu or issues["malformed_csi"]):
            # Never fit a slope to a mix of pre-load and bracketed readings.
            out[name] = dict(samples=len(samples), status="INVALID", counter_status="INVALID")
        else:
            out[name] = measure_clock(name, samples, divisor, ipu=name == "csi" and bool(raster))
            if issues[f"malformed_{name}"]:
                out[name]["status"] = "INVALID"
    if raster and out["csi"]["status"] != "INVALID":
        load_us, lower, upper = zip(*raster)
        out["csi"]["raster_load_host_us"] = dict(samples=len(load_us), min=min(load_us), max=max(load_us),
                                                mean=sum(load_us) / len(load_us))
        # virtual_ms truncates the pre-load reading by up to one ms.
        out["csi"]["raster_load_virtual_max_ns_bounds"] = [max(0, max(lower) - MS + 1), max(upper)]
    out["tsc"]["logged_divisors"] = sorted(divisors)
    if divisors and divisors != {divisor}:
        out["tsc"]["status"] = "FAIL"
        issues["divisor_mismatch"] += 1
    out["a1"] = display(presents, scan, clocks, out)
    if any(issues[k] for k in ("invalid_scan_counters", "scan_latch_mismatch", "duplicate_proof",
                               "malformed_scan", "malformed_present", "malformed_proof")):
        out["a1"]["status"] = "INVALID"
    out["issues"] = issues
    return out


def x86_identity(directory, run):
    """Identify the host, archived executable and actual guest CPU configuration."""
    manifest = json.loads((directory / "run.json").read_bytes())
    digest = manifest["sha256"]["qemu-system-x86_64"]
    command = manifest["command"]
    if (not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)
            or not isinstance(run["machine"], str) or not run["machine"].strip()
            or not isinstance(command, list) or not command or not all(isinstance(s, str) for s in command)
            or Path(command[0]).name != "qemu-system-x86_64"):
        raise ValueError("Missing or invalid x86 identity")

    def option(key):
        if command.count(key) != 1:
            raise ValueError(f"Expected exactly one {key}")
        value = command[command.index(key) + 1]
        if not value or value.startswith("-"):
            raise ValueError(f"Invalid {key}")
        return value

    if (run["legacy_default"] or run["context"].get("accel") != "tcg"
            or option("-accel") != f"tcg,thread=multi,x-lab-divisor={run['clock_divisor']}"):
        raise ValueError("Unconfirmed x86 accelerator or divisor")
    return dict(machine=run["machine"], qemu_sha256=digest, board=option("-machine"),
                cpu=option("-cpu"), smp=option("-smp"),
                cpu_devices=[s for s in command if "-x86_64-cpu," in s])


def compare_rate(measured, reference, key, scale):
    """Accept only overlap with the D1 band, including both endpoint uncertainties."""
    low, high = measured[key + "_bounds"]
    ref_low, ref_high = reference[key + "_bounds"]
    ratio_min, ratio_max = scale * low / ref_high, scale * high / ref_low
    tolerance = LIMITS["rate_ppm"] / PPM
    passed = ratio_min <= 1 + tolerance and ratio_max >= 1 - tolerance
    return dict(status="PASS" if passed else "FAIL", hz=scale * measured[key], d1_hz=reference[key],
                error_ppm=(scale * measured[key] / reference[key] - 1) * PPM,
                error_ppm_bounds=[(ratio_min - 1) * PPM, (ratio_max - 1) * PPM])


def tsc_frequency(directory, run, baseline):
    if baseline is None or run["tsc"]["status"] != "PASS":
        return dict(status="UNVERIFIED", reason="No D1 baseline" if baseline is None
                    else "TSC stability check did not pass")
    result = dict(status="INVALID", baseline=baseline.name)
    try:
        if directory.resolve() == baseline.resolve():
            raise ValueError("Baseline must be an independent run")
        d1 = read_run(baseline)
        if d1["clock_divisor"] != 1 or d1["tsc"]["status"] != "PASS":
            raise ValueError("Expected a stable D1 TSC reference")
        identity = x86_identity(directory, run)
        if identity != x86_identity(baseline, d1):
            raise ValueError("Different x86 identities")
    except (OSError, ValueError, KeyError, TypeError, IndexError) as error:
        return dict(result, error=str(error))
    virtual = compare_rate(run["tsc"], d1["tsc"], "hz_virtual", 1)
    host = compare_rate(run["tsc"], d1["tsc"], "hz_host", run["clock_divisor"])
    return dict(result, status="PASS" if virtual["status"] == host["status"] == "PASS" else "FAIL",
                identity=identity, hz_virtual=virtual, scaled_hz_host=host)


def measure(directory, baseline=None):
    out = read_run(directory)
    tsc = out["tsc"]
    tsc["stability_status"] = tsc["status"]
    tsc["frequency"] = tsc_frequency(directory, out, baseline)
    if tsc["status"] == "PASS":
        if baseline is not None:
            tsc["status"] = tsc["frequency"]["status"]
            if tsc["status"] in ("PASS", "FAIL"):
                tsc["reference"] = f"D1 TSC in {baseline.name}"
        elif out["clock_divisor"] != 1:
            tsc["status"] = "INCOMPLETE"
    statuses = {out[name]["status"] for name in ("kss", "csi", "tsc", "a1")}
    out["status"] = next((s for s in ("INVALID", "FAIL", "SUSPENDED", "DISTURBED",
                                      "INSUFFICIENT", "MISSING", "INCOMPLETE") if s in statuses), "PASS")
    if out["issues"]:
        out["status"] = "FAIL"
    elif out["status"] == "MISSING" and "PASS" in statuses:
        out["status"] = "INCOMPLETE"
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="Archived x86 run directory (L###)")
    parser.add_argument("--baseline", type=Path, help="Independent D1 run with matching x86 identity")
    args = parser.parse_args()
    try:
        report = measure(args.directory, args.baseline)
    except (OSError, ValueError) as error:
        report = dict(run=args.directory.name, status="MISSING" if isinstance(error, FileNotFoundError)
                      else "INVALID", error=str(error))
    print(json.dumps(report, indent=2, allow_nan=False))
    raise SystemExit(report["status"] != "PASS")


if __name__ == "__main__":
    main()
