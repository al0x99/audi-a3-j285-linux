"""Host-clock metrics from the V33G latency analyzer. No guest or browser is started."""
from bisect import bisect_left
import csv
from datetime import datetime
import json
from math import ceil
import re
from statistics import median
from zoneinfo import ZoneInfo


def series(values):
    """Microseconds to milliseconds. Empty samples carry no timing estimate."""
    v = sorted(values)
    if not v:
        return {"n": 0}
    return dict(n=len(v), p50=round(median(v) / 1000, 3),
                p95=round(v[ceil(.95 * len(v)) - 1] / 1000, 3), max=round(v[-1] / 1000, 3))


def rate(times):
    return round((len(times) - 1) * 1e6 / (times[-1] - times[0]), 3) if len(times) > 1 and times[-1] > times[0] else None


def cadence(times):
    gaps = [b - a for a, b in zip(times, times[1:])]
    if any(t < 0 for t in gaps):
        raise ValueError("Non-monotonic event stream")
    return dict(n=len(times), hz=rate(times), interval_ms=series(gaps), over_100ms=sum(t > 100000 for t in gaps))


def records(log, prefix):
    for line in log.splitlines():
        if line.startswith(prefix):
            yield {k: int(v) for k, v in re.findall(r'(\w+)=(\d+)\b', line)}


def nearest(times, value):
    i = bisect_left(times, value)
    return min(times[max(0, i-1):i+1], key=lambda t: abs(t - value))


def drm_clock(console, presents):
    """Use the end frame counter of atomic failures, never the gap times, as anchors."""
    if not presents:
        return {}, []
    period = 16666667 / 1000
    anchors = []
    for stamp, end in re.findall(r'\[([\d.]+)\].*?Atomic update failure on pipe A .*?end=(\d+)', console):
        if presents[0]["frame"] <= int(end) <= presents[-1]["frame"]:
            anchors.append(round(float(stamp) * 1e6) - int(end) * period)
    warnings = re.findall(r'\[([\d.]+)\].*?atomic vblank timeout on Pipe-0', console)
    phase = [p["us"] - p["frame"] * period for p in presents]
    report = dict(warnings=len(warnings), anchors=len(anchors), aligned=False)
    if len(anchors) >= 2:
        report["anchor_span_ms"] = round((max(anchors) - min(anchors)) / 1000, 3)
        median_phase = median(phase)
        report["host_phase_mad_ms"] = round(median(abs(t - median_phase) for t in phase) / 1000, 3)
        if max(anchors) - min(anchors) <= period and report["host_phase_mad_ms"] < period / 1000:
            report["aligned"] = True
            return report, sorted(round(float(t) * 1e6 + median_phase - median(anchors)) for t in warnings)
    return report, []


def gpu_samples(run):
    path = run.parent.parent / "out/gpu.csv"
    resources = run / "resources.jsonl"
    if not path.is_file() or not resources.is_file():
        return []
    with resources.open() as stream:
        first = json.loads(next(stream))
    offset = round(datetime.fromisoformat(first["utc"]).timestamp() * 1e6) - first["host_us"]
    result = []
    with path.open() as stream:
        for row in csv.reader(stream):
            stamp = datetime.strptime(row[0], "%Y/%m/%d %H:%M:%S.%f").replace(tzinfo=ZoneInfo("Europe/Rome"))
            result.append((round(stamp.timestamp() * 1e6) - offset, int(row[2])))
    return result


def overlap(a, b, x, y):
    return max(0, min(b, y) - max(a, x))


def gap_details(a, b, scans, rcs, waits, warnings, gpu):
    lo, hi = a["us"], b["us"]
    row = dict(first_us=lo, last_us=hi, first_frame=a["frame"], last_frame=b["frame"],
               ms=round((hi - lo) / 1000, 3), rgb_delta=b["changes"] - a["changes"],
               ticks=b["tick"] - a["tick"])
    left, right = scans.get(a["tick"]), scans.get(b["tick"])
    for key in ("words", "arms", "vack", "missed", "vmerged", "fmerged"):
        row[key] = right[key] - left[key] if left and right and key in left and key in right else None
    # The middle half of scan ticks excludes the two flips bordering a pause.
    cut = ceil(row["ticks"] / 4)
    x, y = scans.get(a["tick"] + cut), scans.get(b["tick"] - cut)
    row["mid_words"] = y["words"] - x["words"] if x and y and row["ticks"] > 2 * cut else None
    phases = [0, 0, 0]
    for event in rcs:
        end = event["end_us"]
        if end <= lo:
            continue
        for i, key in enumerate(("wait_us", "draw_us", "queued_us")):
            begin = end - event[key]
            phases[i] += overlap(lo, hi, begin, end)
            end = begin
        if end >= hi:
            break
    for name, value in zip(("wait_ms", "draw_ms", "queued_ms"), phases):
        row[name] = value / 1000 if rcs else None
    row["rcs_covered_ms"] = sum(phases) / 1000 if rcs else None
    # A closed ACK -> IS_ACK interval is on the same host monotonic clock as APL present.
    hits = [(x, y, seq) for x, y, seq in waits if y > lo and x < hi]
    longest = max(hits, key=lambda hit: overlap(lo, hi, hit[0], hit[1]), default=None)
    row["csi_seq"] = longest[2] if longest else None
    row["is_wait_overlap_ms"] = overlap(lo, hi, *longest[:2]) / 1000 if longest else (0 if waits else None)
    row["clear_to_resume_ms"] = (hi - longest[1]) / 1000 if longest else None
    row["drm_minus_resume_ms"] = (nearest(warnings, hi) - hi) / 1000 if warnings else None
    mhz = [v for t, v in gpu if lo <= t < hi]
    row["gpu_samples"] = len(mhz)
    row["mhz"] = median(mhz) if mhz else None
    return row


def summarize(gaps, waits, begin, last):
    duration = sum(g["ms"] for g in gaps)
    def coincidences(threshold):
        return sum((g["is_wait_overlap_ms"] or 0) > threshold for g in gaps) if waits else None
    long_waits = [(max(x, begin), min(y, last)) for x, y, _ in waits if overlap(begin, last, x, y) > 50000]
    matched = sum(any(overlap(x, y, g["first_us"], g["last_us"]) > 50000 for g in gaps) for x, y in long_waits)
    # Negative control: translate CSI waits by half a second, wrapping at the window boundary.
    shifted = [(x + shift, y + shift) for x, y in long_waits for shift in (500000, 500000 - (last - begin))]
    control = sum(any(overlap(g["first_us"], g["last_us"], x, y) > 50000 for x, y in shifted) for g in gaps)
    delayed = [g for g in gaps if (g["is_wait_overlap_ms"] or 0) > 50]
    phases = [round(g["start_s"] * 60) % 60 for g in gaps]
    peak = max(sorted(set(phases)), key=phases.count, default=None)
    return dict(n=len(gaps), total_ms=round(duration, 3), longest_ms=max((g["ms"] for g in gaps), default=None),
                peak_phase_60ths=peak, peak_count=phases.count(peak),
                zero_mid_words=sum(g["mid_words"] == 0 for g in gaps),
                measured_mid_words=sum(g["mid_words"] is not None for g in gaps),
                no_rgb_change=sum(g["rgb_delta"] == 0 for g in gaps),
                continuous_vack=sum(g["vack"] == g["ticks"] and g["missed"] == 0 for g in gaps),
                rcs_pct=round(100 * sum(g["rcs_covered_ms"] for g in gaps) / duration, 3)
                if gaps and gaps[0]["rcs_covered_ms"] is not None else None,
                is_overlap_gt50=coincidences(50), is_overlap_gt100=coincidences(100),
                shifted_is_overlap_gt50=control if waits and last - begin > 500000 else None,
                is_waits_gt50=len(long_waits) if waits else None, is_waits_matched=matched if waits else None,
                clear_to_resume_ms=series(g["clear_to_resume_ms"] * 1000 for g in delayed),
                drm_within_50ms=sum(abs(g["drm_minus_resume_ms"]) <= 50 for g in gaps)
                if gaps and gaps[0]["drm_minus_resume_ms"] is not None else None)


def display(run, log, steady, label, window=None):
    console = (run / "console").read_text(errors="replace") if (run / "console").exists() else ""
    all_p = list(records(log, "APL present us="))
    p = [e for e in all_p if e["draws"] > 0]
    if window:
        p = [e for e in p if window[0] <= e["us"] <= window[1]]
    scans = {e["ticks"]: e for e in records(log, "APL scan ticks=")}
    report = dict(cuda="APL CUDA raster on NVIDIA" in log and "APL CUDA raster off" not in log,
                  all_presents=len(all_p), drawn_presents=len(p), scans=len(scans))
    if len(p) < 2:
        return report, []
    origin = all_p[0]["us"]
    begin, last = p[0]["us"], p[-1]["us"]
    rcs = list(records(log, "APL RCS context="))
    asserted = {e["seq"]: e["host_us"] for e in records(log, "APL CSI asserted ")}
    ack = {e["seq"]: e["host_us"] for e in records(log, "APL CSI ack ")}
    clear = {e["seq"]: e["host_us"] for e in records(log, "APL CSI is_ack ")}
    waits = sorted((x, clear[k], k) for k, x in ack.items() if k in clear and clear[k] >= x)
    drm, warnings = drm_clock(console, all_p)
    gpu = [] if window else gpu_samples(run)
    gaps = []
    for a, b in zip(p, p[1:]):
        if b["us"] - a["us"] > 100000:
            row = dict(run=label, start_s=(a["us"] - origin) / 1e6)
            row.update(gap_details(a, b, scans, rcs, waits, warnings, gpu))
            gaps.append(row)
    threshold = origin + round(steady * 1e6)
    if window:
        report["rcs"] = {key + "_ms": series(e[key + "_us"] for e in rcs if begin <= e["end_us"] <= last)
                         for key in ("queued", "draw", "wait")}
        report["gaps"] = summarize(gaps, waits, begin, last)
        report["longest_gap"] = max(gaps, key=lambda gap: gap["ms"], default=None)
        return report, gaps
    after = [g for g in gaps if g["first_us"] >= threshold]
    changes = p[-1]["changes"] - p[0]["changes"]
    report.update(first_s=(begin - origin) / 1e6, last_s=(last - origin) / 1e6,
                  tail_ticks=max(scans) - p[-1]["tick"] if scans else None,
                  present=cadence([e["us"] for e in p]), rgb_changes=changes,
                  rgb_hz=round(changes * 1e6 / (last - begin), 3),
                  rcs_draw_ms=series(r["draw_us"] for r in rcs if begin < r["end_us"] <= last),
                  assert_to_ack_ms=series(ack[k] - asserted[k] for k in ack.keys() & asserted.keys()),
                  ack_to_clear_ms=series(y - x for x, y, _ in waits),
                  ack_pairs=len(waits), ack_without_clear=len(ack.keys() - clear.keys()), drm=drm,
                  gaps=summarize(gaps, waits, begin, last), steady_from_s=steady,
                  steady_gaps=summarize(after, waits, max(begin, threshold), last))
    if gpu:
        report["windows"] = []
        for start in (12, 28, 48):
            lo, hi = origin + start * 1000000, origin + (start + 8) * 1000000
            samples = [v for t, v in gpu if lo <= t < hi]
            report["windows"].append(dict(start_s=start, end_s=start + 8, samples=len(samples),
                                          mhz=median(samples) if samples else None,
                                          hz=sum(lo <= x["us"] < hi for x in p) / 8,
                                          gaps_starting=sum(lo <= g["first_us"] < hi for g in gaps)))
    return report, gaps


def publications(rows):
    times = [r["monotonic_us"] for r in rows]
    changes = sum(a["sha256"] != b["sha256"] for a, b in zip(rows, rows[1:]))
    elapsed = times[-1] - times[0]
    return dict(published=cadence(times), hashes=len({r["sha256"] for r in rows}),
                hash_changes=changes, changed_hz=round(changes * 1e6 / elapsed, 3) if elapsed else None)
