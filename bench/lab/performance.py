"""Compare closed Linux x86 recordings on the host CLOCK_MONOTONIC timebase.

    python -B lab/performance.py L079 L081 L078

Run IDs use --runs or the local bench. Absolute run directories work too.
Read resources.py and analyze.py archives, recheck A1 against qemu.log with
timebase.py, and emit one JSON document on stdout. No live probes or exports.
"""
import argparse
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
import hashlib
from itertools import chain, pairwise
import json
from pathlib import Path
import re
import statistics
import sys
from typing import NamedTuple

if __name__ == "__main__":
    sys.dont_write_bytecode = True
if __package__:
    from . import retention, timebase
else:
    import retention, timebase


RUNS = Path(__file__).resolve().parents[1] / ".local-mmi/linux/runs"
MIN_LATCHES = 232
SAMPLE, STRIDE = 256, 4096
SERIAL_PROFILE = "k29-kvm-memo-refresh-clock-ipu-simd-scan-serial-dac"
COUNT_PROFILE = "k29-kvm-memo-refresh-clock-ipu-simd-scan-cost-count-dac"
ABBA_MODES = ("off", "use", "use", "off")


def load(directory, name, default=None):
    path = directory / name
    return json.loads(path.read_bytes()) if path.is_file() else default


def distribution(values):
    values = sorted(values)
    if not values:
        return None
    percentiles = statistics.quantiles(values, n=100, method="inclusive") if len(values) > 1 else values * 99
    return dict(n=len(values), total=sum(values), mean=statistics.fmean(values),
                median=statistics.median(values), p95=percentiles[94], p99=percentiles[98], maximum=values[-1])


def minimum_rate(stamps, duration_us, until=None):
    """Minimum over full windows (start, start + duration], including any observed silent tail."""
    if duration_us <= 0:
        raise ValueError("Expected a positive window duration")
    if not stamps:
        return None
    deadline = stamps[-1] if until is None else max(stamps[-1], until)
    end = deadline - duration_us
    right = 0
    minimum = None
    for left, start in enumerate(stamps):
        if start > end:
            break
        # A window can lose an event only when its left edge passes that event.
        right = max(right, left + 1)
        while right < len(stamps) and stamps[right] <= start + duration_us:
            right += 1
        count = right - left - 1
        minimum = count if minimum is None else min(count, minimum)
    return None if minimum is None else minimum * 1e6 / duration_us


def cadence(stamps, until=None):
    """Keep the original first-to-last average alongside rates that account for a silent tail."""
    gaps = [b - a for a, b in pairwise(stamps)]
    out = dict(count=len(stamps), hz_host=None)
    if gaps and min(gaps) <= 0:
        return dict(out, status="INVALID")
    if until is not None:
        out["hz_through_end"] = (len(gaps) * 1e6 / (until - stamps[0])
                                 if stamps and until >= stamps[-1] and until > stamps[0] else None)
    if gaps or (stamps and until is not None):
        out.update(lowest_hz_1s=minimum_rate(stamps, 1_000_000, until),
                   lowest_hz_10s=minimum_rate(stamps, 10_000_000, until))
    if not gaps:
        return dict(out, status="INSUFFICIENT")
    span = stamps[-1] - stamps[0]
    return dict(out, status="MEASURED", span_us=span, hz_host=len(gaps) * 1e6 / span,
                gap_us=distribution(gaps))


def render(directory):
    """Only time successful guest returns if the probe observed every return."""
    events = retention.timeline(directory, None)
    totals = load(directory, "totals.json", {})
    summary = totals.get("render.result")
    if not events or not summary:
        return dict(status="MISSING", hz_host=None)
    ends = [e["us"] for e in events if e["name"] == "observation.end"]
    rows = [e for e in events if e["name"] == "render.result"]
    if (len(ends) != 1 or summary["mismatches"] or summary["count"] != len(rows)
            or (rows and summary["last_us"] != rows[-1]["us"])
            or any(e["n"] != i or e.get("rax") is None for i, e in enumerate(rows, 1))):
        return dict(status="INCOMPLETE", sampled=len(rows), returned=summary["count"], hz_host=None)
    end = ends[0]
    rows = [e for e in rows if 0 <= e["us"] <= end]
    times = [e["us"] for e in rows if e["rax"] == 0]
    out = dict(cadence(times, end), returned=len(rows), failed=len(rows) - len(times), call_us=None,
               tail_us=end - times[-1] if times else None)
    starts = [e for e in events if e["name"] == "render.frame" and 0 <= e["us"] <= end]
    if (rows and len(starts) in (len(rows), len(rows) + 1)
            and not totals.get("render.frame", {}).get("mismatches", 1)
            and all(a["n"] == b["n"] and a["us"] <= b["us"]
                    and (i + 1 == len(starts) or b["us"] <= starts[i + 1]["us"])
                    for i, (a, b) in enumerate(zip(starts, rows)))):
        out["call_us"] = distribution(b["us"] - a["us"] for a, b in zip(starts, rows) if b["rax"] == 0)
    return out


class Latch(NamedTuple):
    us: int
    latch: int
    draws: int
    fragments: int
    crc: str
    target_draws: int


class Draw(NamedTuple):
    ps: str
    pixels: int
    render_us: int
    close_us: int
    parallel_draws: int | None = None
    parallel_pixels: int | None = None


class Scene(NamedTuple):
    end_latch: int
    crc: str
    fragments: int
    gap_us: int
    render_us: int
    close_us: int


def nonparallel_sample(costs):
    """Count directly observed fallback draws, without inferring SIMD eligibility."""
    serial = []
    unclassified = 0
    for index, cost in costs.items():
        prev = costs.get(index - 1)
        if index != 1 and prev is None:
            unclassified += 1
            continue
        d, p = (prev.parallel_draws, prev.parallel_pixels) if prev else (0, 0)
        if None in (d, p, cost.parallel_draws, cost.parallel_pixels):
            unclassified += 1
        elif (cost.parallel_draws, cost.parallel_pixels) == (d, p):
            serial.append(cost)
        elif (cost.parallel_draws, cost.parallel_pixels) != (d + 1, p + cost.pixels):
            unclassified += 1
    if unclassified == len(costs):
        return None
    return dict(draws=len(serial), pixels=sum(c.pixels for c in serial),
                render_us=sum(c.render_us for c in serial), close_us=sum(c.close_us for c in serial),
                unclassified_cost_rows=unclassified)


def serial_costs(costs, latches, issues):
    """Recover serial counts only. Unanchored cost windows have no exact pixel total."""
    totals = {0: 0}
    for p in latches:
        if totals.setdefault(p.draws, p.fragments) != p.fragments:
            issues["serial8_latch_order"] += 1
    # APL cost is sparse. Propagate each DMA anchor only across consecutive
    # samples, in either direction, never across an unrecorded draw.
    for index in sorted(costs, reverse=True):
        if index in totals:
            before = totals[index] - costs[index].pixels
            if before < 0 or totals.setdefault(index - 1, before) != before:
                issues["serial8_fragment_delta"] += 1
    limits = {}
    prior = draws = pixels = 0
    exact = 0
    for index in sorted(costs):
        cost = costs[index]
        if index - 1 in totals:
            after = totals[index - 1] + cost.pixels
            if totals.setdefault(index, after) != after:
                issues["serial8_fragment_delta"] += 1
        d, p = cost.parallel_draws, cost.parallel_pixels
        if d is None or p is None:
            issues["serial8_missing_counters"] += 1
            continue
        if (not 0 <= d - draws <= index - prior or p < pixels
                or (d == draws and p != pixels)
                or (index == prior + 1 and d > draws and p - pixels != cost.pixels)):
            issues["serial8_cost_order"] += 1
        serial = totals[index] - p if index in totals else None
        if serial is not None:
            if serial < exact:
                issues["serial8_cost_order"] += 1
            exact = serial
        limits[index] = (index - d, serial)
        prior, draws, pixels = index, d, p
    return limits


def pixel8_evidence(mode, command, records, issues, costs, latches, *, markers=None):
    return vector_evidence("pixel8", mode, command, records, issues, costs, latches, markers=markers)


def vector_evidence(path, mode, command, records, issues, costs, latches, *,
                     enabled=None, parallel=(), markers=None):
    """Reconcile one SIMD path with its own counters, draw costs and DMA latches."""
    serial = path == "serial8"
    devices = [arg.split(",")[1:] for arg in command if arg.startswith("apollo-500,")]

    def settings(key):
        return [v for dev in devices for v in dev if v.split("=", 1)[0] == key]

    def issue(reason):
        issues[f"{path}_{reason}"] += 1

    if (enabled if serial else mode) is None and not settings(f"x-{path}") and not records:
        return dict(status="NOT TESTED")
    if serial:
        if records and issues.get("invalid_cost"):
            issue("cost_log")
        on = enabled == "True"
        if (enabled not in ("True", "False") or settings("x-serial8") != (["x-serial8=on"] if on else [])
                or (on and mode not in ("verify", "use"))):
            issue("configuration")
    modes = {"off": 0, "verify": 1, "use": 2}
    expected = modes.get(mode)
    if (expected is None or len(devices) != 1
            or settings("x-pixel8") != ([f"x-pixel8={expected}"] if expected else [])):
        issue("configuration")
    if serial and not on:
        expected, mode = 0, "off"
    draws = blocks = last = mismatches = intersections = unbracketed = 0
    last_sample = None
    sampled = sorted(costs)
    if records and any(b.draws < a.draws or b.fragments < a.fragments for a, b in pairwise(latches)):
        issue("latch_order")
    if serial:
        limits = serial_costs(costs, latches, issues) if records else {}
    else:
        limits = {i: (c.parallel_draws, c.parallel_pixels) for i, c in costs.items()}
    # Serial markers have their own ordinal sequence. A draw cannot have
    # both paths, even outside the periodic cost window.
    parallel_draws = sorted(parallel)
    bounds = 0
    last_bound = None
    prior_floor = 0
    last_exact = None
    window = window_start = 0
    prefix = b"APL " + path.encode()
    pattern = re.compile(prefix + rb" mode=([12]) draws=(\d{1,20}) blocks=(\d{1,20}) "
                         rb"draw=(\d{1,20}) ps=([0-9a-f]{8})\n")
    for line in records:
        if line.startswith(prefix + b" mismatch"):
            mismatches += 1
            issue("mismatch")
            continue
        match = pattern.fullmatch(line)
        if not match:
            issue("malformed")
            continue
        observed, n, total, index = map(int, match.groups()[:4])
        following = draws + 1 if draws < 8 else 128 if draws == 8 else draws + 128
        if (observed != expected or n != following or total - blocks < n - draws
                or index - last < n - draws or max(n, total, index) >= 1 << 64):
            issue("sequence")
            continue
        pos = bisect_left(sampled, index)
        previous = sampled[pos - 1] if pos else 0
        count, _ = limits.get(previous, (0, 0))
        if count is None or n > count + index - previous:
            issue("exceeds_previous_draws")
        next_draws, next_pixels = (limits.get(sampled[pos], (None, None))
                                    if pos < len(sampled) else (None, None))
        if pos < len(sampled) and (next_draws is None or next_draws < n
                                  or (next_pixels is None and not serial)
                                  or (next_pixels is not None and next_pixels < 8 * total)):
            issue("exceeds_next_draws")
        if serial:
            other = bisect_left(parallel_draws, index)
            if previous != window:
                # The first marker in the gap proves just one draw there.
                # All increments between markers in that gap also belong to it.
                window, window_start = previous, n - 1
            if (index in parallel or (other and n + parallel[parallel_draws[other - 1]][0] > index)
                    or (next_draws is not None and count is not None and next_draws - count < n - window_start)):
                issue("draw_overlap")
        # A late marker may have no subsequent cost sample. Bound both its
        # cumulative count and the increase since the previous marker by DMA
        # presentations. Use the latch strictly before the prior draw as floor.
        upper = bisect_left(latches, index, key=lambda p: p.draws)
        if upper < len(latches):
            latch = latches[upper]
            budget = latch.fragments
            if serial:
                # The last measured parallel total is a floor, not the
                # parallel total at this latch. Keep the unobserved part open.
                hi = bisect_right(sampled, latch.draws)
                mark = bisect_right(parallel_draws, latch.draws)
                budget -= max((costs[sampled[hi - 1]].parallel_pixels or 0) if hi else 0,
                              parallel[parallel_draws[mark - 1]][1] if mark else 0)
            if (8 * total > budget or 8 * (total - blocks) > latch.fragments - prior_floor
                    or (serial and last_exact and 8 * (total - last_exact[0]) > budget - last_exact[1])):
                issue("exceeds_latch_fragments")
            else:
                bounds += 1
                last_bound = dict(latch=latch.latch, draws=latch.draws, fragments=latch.fragments)
                if serial:
                    last_bound["serial_pixels_upper"] = budget
            prior_floor = latches[upper - 1].fragments if upper else 0
        elif next_pixels is None:
            issue("no_upper_bound")
        if (index - 1) % STRIDE < SAMPLE:
            cost = costs.get(index)
            prior = costs.get(index - 1)
            # A matching shader and pixel count do not tell us which path ran.
            # A counter that survived a partial sample can still contradict it.
            if index == 1:
                prior = Draw("", 0, 0, 0, 0, 0)
            path_ok = True
            if cost and prior:
                deltas = ((prior.parallel_draws, cost.parallel_draws, 0 if serial else 1),
                          (prior.parallel_pixels, cost.parallel_pixels, 0 if serial else cost.pixels))
                if any(a is not None and b is not None and b - a != step for a, b, step in deltas):
                    issue("path_disagrees")
                    path_ok = False
                if any(a is None or b is None for a, b, _ in deltas):
                    issue("incomplete_path")
                    path_ok = False
            elif (index - 1) % STRIDE:
                issue("incomplete_path")
                path_ok = False
            else:
                # The draw preceding a new sampling window was not recorded.
                unbracketed += 1
                path_ok = False
            if (cost is None or cost.ps != match[5].decode() or next_draws is None
                    or next_draws < n or cost.pixels < 8
                    or (next_pixels is None and not serial)
                    or (next_pixels is not None and next_pixels < total * 8)
                    or (n == draws + 1 and (total - blocks) * 8 > cost.pixels)
                    or (last_exact and next_pixels is not None
                        and (total - last_exact[0]) * 8 > next_pixels - last_exact[1])):
                issue("cost_disagrees")
            elif path_ok:
                intersections += 1
                last_sample = dict(draw=index, blocks=total, vector_pixels=total * 8)
                last_sample["serial_pixels" if serial else "parallel_pixels"] = next_pixels
                if next_pixels is not None:
                    last_exact = (total, next_pixels)
        if markers is not None:
            markers[index] = (n, 8 * total)
        draws, blocks, last = n, total, index
    if expected and not draws:
        issue("no_samples")
    invalid = any(k.startswith(path + "_") and v for k, v in issues.items())
    return dict(status="INVALID" if invalid else {"off": "OFF", "verify": "VERIFIED", "use": "ACTIVE"}[mode],
                mode=mode, records=len(records), mismatches=mismatches, last_draw=last or None,
                latch_bounds=bounds, last_latch_bound=last_bound,
                cost_matches=intersections, unbracketed_costs=unbracketed, last_cost_match=last_sample,
                vector_draws_min=draws, vector_blocks_min=blocks, vector_pixels_min=8 * blocks,
                compared_pixels_min=8 * blocks if mode == "verify" and not invalid else None)


def memo_evidence(mode, samples, issues):
    """Keep cumulative log checkpoints separate from the first-to-last latch window."""
    last = samples[-1] if samples else None
    if last:
        observed = {1: "verify", 2: "use"}[last["mode"]]
        if mode is not None and mode != observed:
            issues["memo_mode"] += 1
        mode = observed
    invalid = any(issues.get(k) for k in ("invalid_memo", "memo_mismatch", "memo_mode"))
    status = "SAMPLED" if last else "DISABLED" if mode == "off" else "UNOBSERVED"
    # Verify counts hits before comparing them but still renders every draw.
    skipped = 0 if mode in ("verify", "off") else last["fragments"] if last else None
    return dict(status="INVALID" if invalid else status, mode=mode, samples=len(samples),
                mismatches=issues.get("memo_mismatch", 0), last_checkpoint=last,
                skipped_fragments_min=None if invalid else skipped,
                scope="Cumulative over the whole QEMU log through the last sampled lookup.")


def profile(path, pixel_records=None, serial_records=None, memo_records=None):
    """Keep the per-latch counters and cost records omitted by timebase.display."""
    proofs, costs, latches = {}, {}, []
    issues = Counter()
    previous = 0
    last_memo = None
    with path.open("rb") as stream:
        for line in stream:
            if pixel_records is not None and line.startswith(b"APL pixel8"):
                pixel_records.append(line)
                continue
            if serial_records is not None and line.startswith(b"APL serial8"):
                serial_records.append(line)
                continue
            if line.startswith(b"APL memo mismatch"):
                issues["memo_mismatch"] += 1
                continue
            if not line.startswith((b"APL cost ", b"APL present ", b"APL proof ", b"APL memo ")):
                continue
            kind = line.split(None, 2)[1]
            try:
                fields = [w.split(b"=", 1) for w in line.split()[2:]]
                row = dict(fields)
                if len(fields) != len(row):
                    raise ValueError("Duplicate field")
                if kind == b"memo":
                    sample = {name: timebase.number(row, name.encode()) for name in
                              ("mode", "tests", "hits", "fragments", "stores", "bytes")}
                    if (sample["mode"] not in (1, 2) or not sample["tests"]
                            or sample["hits"] + sample["stores"] > sample["tests"]
                            or sample["hits"] > sample["fragments"]
                            or last_memo and (sample["mode"] != last_memo["mode"]
                                              or sample["tests"] <= last_memo["tests"]
                                              or any(sample[k] < last_memo[k] for k in ("hits", "fragments", "stores")))):
                        raise ValueError("Invalid cumulative memo counters")
                    last_memo = sample
                    if memo_records is not None:
                        memo_records.append(sample)
                    continue
                if kind == b"cost":
                    n = timebase.number(row, b"draw")
                    if (n <= previous or (n - 1) % STRIDE >= SAMPLE
                            or not re.fullmatch(rb"[0-9a-f]{8}", row[b"ps"])):
                        raise ValueError("Unexpected draw index or shader")
                    previous = n
                    costs[n] = Draw(row[b"ps"].decode(), timebase.number(row, b"pixels"),
                                    timebase.number(row, b"render_us"), timebase.number(row, b"close_us"),
                                    timebase.number(row, b"parallel_draws") if b"parallel_draws" in row else None,
                                    timebase.number(row, b"parallel_pixels") if b"parallel_pixels" in row else None)
                    continue
                key = timebase.number(row, b"tick"), timebase.number(row, b"frame")
                if kind == b"proof":
                    if key in proofs:
                        raise ValueError("Duplicate proof")
                    proofs[key] = row
                    continue
                proof = proofs.pop(key, None)
                if not timebase.number(row, b"different"):
                    continue
                if (not timebase.verified(row, proof) or not re.fullmatch(rb"[0-9a-f]{8}", proof[b"scan"])
                        or not re.fullmatch(rb"[0-9a-f]{8}", row[b"live"])
                        or proof.get(b"us", row[b"us"]) != row[b"us"]):
                    issues["unverified"] += 1
                    continue
                counters = [timebase.number(row, k) for k in (b"us", b"latch", b"draws", b"fragments")]
                if not all(counters):
                    raise ValueError("Empty latch")
                latches.append(Latch(*counters, proof[b"scan"].decode(), timebase.number(proof, b"draws")))
            except (KeyError, ValueError):
                issues["invalid_" + kind.decode()] += 1
    if proofs:
        issues["unmatched_proof"] = len(proofs)
    return latches, costs, issues


def adjacent(a, b):
    return b.latch == a.latch + 1 and b.us > a.us and b.draws > a.draws and b.fragments > a.fragments


def fastest(latches, minimum=MIN_LATCHES):
    """Maximize host Hz over all consecutive verified windows of at least minimum latches."""
    # A window of >= 2m gaps splits into two eligible windows. At least one
    # has a mean gap no larger than the original. Prefer shorter ties.
    m = minimum - 1
    start = 0
    best = None
    for j, b in enumerate(latches):
        if j and not adjacent(latches[j - 1], b):
            start = j
        for gaps in range(m, min(2 * m, j - start + 1)):
            duration = b.us - latches[j - gaps].us
            if (best is None or duration * best[1] < best[0] * gaps
                    or (duration * best[1] == best[0] * gaps and gaps < best[1])):
                best = duration, gaps, j
    if best is None:
        return None
    _, gaps, j = best
    selected = latches[j - gaps:j + 1]
    crcs = {p.crc for p in selected}
    return dict(cadence([p.us for p in selected]), first_latch=selected[0].latch,
                last_latch=selected[-1].latch, distinct_crc=len(crcs),
                constant_crc=selected[0].crc if len(crcs) == 1 else None,
                crc_changes=sum(a.crc != b.crc for a, b in pairwise(selected)),
                draws=selected[-1].draws - selected[0].draws,
                fragments=selected[-1].fragments - selected[0].fragments)


def draw_summary(draws):
    shaders = defaultdict(list)
    for draw in draws:
        shaders[draw.ps].append(draw)
    by_shader = [dict(ps=k, count=len(v), render_us=sum(d.render_us for d in v),
                      close_us=sum(d.close_us for d in v), fragments=sum(d.pixels for d in v))
                 for k, v in shaders.items()]
    return dict(count=len(draws), render_us=distribution(d.render_us for d in draws),
                close_us=distribution(d.close_us for d in draws),
                render_and_close_us=distribution(d.render_us + d.close_us for d in draws),
                shader_count=len(shaders),
                top_by_render_us=sorted(by_shader, key=lambda row: -row["render_us"])[:8])


def gpu(latches, costs, issues):
    """Each scene covers (previous.draws, current.draws] between two verified latches."""
    out = dict(cost_rows=len(costs), intervals=max(0, len(latches) - 1))
    if len(latches) < 2:
        return dict(out, status="INSUFFICIENT")
    first, last = latches[0], latches[-1]
    if all(adjacent(a, b) for a, b in pairwise(latches)):
        span = last.us - first.us
        rate = (last.fragments - first.fragments) / span
        out.update(draws=last.draws - first.draws, fragments=last.fragments - first.fragments,
                   draws_per_host_s=(last.draws - first.draws) * 1e6 / span,
                   million_presented_fragments_per_host_s=rate, million_fragments_per_host_s=rate)
    if issues.get("invalid_cost"):
        return dict(out, status="INVALID_COST_TRACE")
    # Distinguish lost cost rows from the deliberate unsampled part of a block.
    blocks, tail = divmod(last.draws, STRIDE)
    expected = blocks * SAMPLE + min(tail, SAMPLE)
    recorded = sum(n <= last.draws for n in costs)
    out.update(expected_cost_rows_to_last_latch=expected, missing_cost_rows_to_last_latch=expected - recorded,
               periodic_draws=draw_summary(costs.values()))
    histogram = Counter()
    eligible = Counter()
    excluded = Counter()
    draws = []
    scenes = defaultdict(list)
    for a, b in pairwise(latches):
        n = b.draws - a.draws
        if not adjacent(a, b) or a.draws != a.target_draws or b.draws != b.target_draws:
            excluded["unmatched_boundaries"] += 1
            continue
        histogram[n] += 1
        # Keep identical redraws of distinct images separate even at the same draw count.
        key = n, b.crc if a.crc == b.crc else ""
        eligible[key] += 1
        if n > SAMPLE or any(i not in costs for i in range(a.draws + 1, b.draws + 1)):
            excluded["unsampled_draws"] += 1
            continue
        batch = [costs[i] for i in range(a.draws + 1, b.draws + 1)]
        if sum(d.pixels for d in batch) != b.fragments - a.fragments:
            excluded["fragment_mismatch"] += 1
            continue
        elapsed = b.us - a.us
        render_us, close_us = sum(d.render_us for d in batch), sum(d.close_us for d in batch)
        if render_us + close_us > elapsed:
            excluded["inconsistent_duration"] += 1
            continue
        draws.extend(batch)
        scenes[key].append(Scene(b.latch, b.crc, b.fragments - a.fragments, elapsed, render_us, close_us))

    def summary(group):
        gap = distribution(s.gap_us for s in group)
        cost = distribution(s.render_us + s.close_us for s in group)
        return dict(count=len(group), distinct_end_crc=len({s.crc for s in group}),
                    fragments=distribution(s.fragments for s in group), gap_us=gap,
                    render_us=distribution(s.render_us for s in group),
                    close_us=distribution(s.close_us for s in group), render_and_close_us=cost,
                    render_and_close_pct_of_gap=100 * cost["total"] / gap["total"] if gap else None)

    complete = [s for group in scenes.values() for s in group]
    status = "MISSING" if not costs else "INCOMPLETE" if recorded < expected else "SAMPLED"
    return dict(out, status=status, intervals_by_draw_count=histogram,
                excluded=excluded, complete_intervals=summary(complete),
                draws_in_complete_intervals=draw_summary(draws),
                scenes=[dict(draws=n, crc_changed=not crc, constant_crc=crc or None, eligible=eligible[n, crc],
                             end_latches=[s.end_latch for s in group], **summary(group))
                        for (n, crc), group in sorted(scenes.items())])


def thread_group(thread, pid):
    name = thread["name"]
    if thread["tid"] == pid:
        return "main"
    if name == "j285-gen9":
        return "gen9_helpers"
    if name == "j285-rcs":
        return "gen9_render"
    if name.startswith(("CPU ", "ALL CPUs/")):
        return "vcpu"
    return "other"


def thread_excess_us(elapsed_us, cpu_pct, latest_read_us):
    """Conservative excess of one thread's accounted CPU over its sampling window."""
    # resources.py rounds percentages to .001 and truncates timestamps to us.
    # One logical CPU is 200,000 half-steps of .001 percentage points.
    min_cpu_us = (2 * round(cpu_pct * 1000) - 1) * (elapsed_us - 1) // 200_000
    return max(0, min_cpu_us - latest_read_us)


def x86_window(directory, latches, max_sample_us=None):
    """Weight rounded per-thread samples by their full host interval inside A1."""
    path = directory / "resources.jsonl"
    if not path.is_file() or len(latches) < 2:
        return None
    groups = Counter()
    elapsed = intervals = 0
    accounting = None
    if max_sample_us is not None:
        if type(max_sample_us) is not int or max_sample_us < 0:
            raise ValueError("Invalid resource sampling duration")
        accounting = dict(max_sample_us=max_sample_us, thread_samples=0, overruns=0, largest=None)
    first, last = latches[0].us, latches[-1].us
    with path.open("rb") as stream:
        rows = map(json.loads, stream)
        end = next(rows, {}).get("host_us")
        for after, following in pairwise(chain(rows, (None,))):
            start, end = end, after["host_us"]
            if not first <= start < end <= last:
                continue
            processes = [p for p in after["processes"] if p["exe"] == "qemu-system-x86_64"]
            if len(processes) != 1 or processes[0]["cpu_pct"] is None:
                continue
            process = processes[0]
            elapsed += end - start
            intervals += 1
            for thread in process["threads"]:
                pct = thread["cpu_pct"]
                if pct is None:
                    continue
                groups[thread_group(thread, process["pid"])] += pct * (end - start)
                if accounting is None:
                    continue
                accounting["thread_samples"] += 1
                if pct <= 100:
                    continue
                # The read must finish within the longest pass and before the next
                # one starts. Allow one extra us per truncated duration or endpoint.
                bound = end - start + max_sample_us + 2
                if following and following["host_us"] >= end:
                    bound = min(bound, following["host_us"] - start + 1)
                excess = thread_excess_us(end - start, pct, bound)
                if excess:
                    accounting["overruns"] += 1
                    if not accounting["largest"] or excess > accounting["largest"]["min_excess_us"]:
                        accounting["largest"] = dict(start_us=start, end_us=end, tid=thread["tid"],
                                                     name=thread["name"], cpu_pct=pct, max_elapsed_us=bound,
                                                     min_excess_us=excess)
    if not elapsed:
        return None
    return dict(intervals=intervals, measured_s=elapsed / 1e6, coverage=elapsed / (last - first),
                cpu_pct=round(sum(groups.values()) / elapsed, 3),
                thread_accounting=accounting,
                group_cpu_pct={k: round(v / elapsed, 3) for k, v in groups.items()})


def cpu(resources, directory, latches):
    """Use one process denominator even when helpers appeared after boot."""
    if not resources:
        return dict(status="MISSING")
    processes = []
    for process in resources["processes"]:
        elapsed = process["measured_ns"]
        groups = Counter()
        threads = Counter()
        for thread in process["threads"]:
            group = thread_group(thread, process["pid"])
            groups[group] += thread["cpu_ns"]
            threads[group] += 1
        if sum(groups.values()) != process["cpu_ns"]:
            raise ValueError("Thread and process CPU totals disagree")
        pct = {k: round(ns * 100 / elapsed, 3) if elapsed else None for k, ns in groups.items()}
        processes.append(dict(exe=process["exe"], measured_s=elapsed / 1e9, threads=threads,
                              cpu_pct=round(100 * process["cpu_ns"] / elapsed, 3) if elapsed else None,
                              group_cpu_pct=pct, wait_ms=process["wait_ns"] / 1e6,
                              peak_rss_kib=process.get("peak_rss_kib")))
    return dict(result=resources["result"], samples=resources["samples"], missed=resources["missed"],
                peak_rss_kib=resources.get("peak_rss_kib"),
                processes=processes, x86_between_latches=x86_window(directory, latches, resources.get("max_sample_us")))


def outputs(directory, latches, until=None):
    planes = load(directory, "planes.json")
    published = load(directory, "published.json")
    recording = load(directory, "recording.json", {})
    out = dict(plane_samples=None, publications=None, csi_dma=None, video_acquisitions=None, browser_fps=None)
    if planes is not None:
        out["plane_samples"] = dict(cadence([t for t, _ in planes], until),
                                    modes=Counter(state["mode"] for _, state in planes))
    if published is not None:
        hashes = [p["sha256"] for p in published]
        times = [p["host_us"] for p in published]
        out["publications"] = dict(cadence(times, until), distinct_sha256=len(set(hashes)),
                                   changes=sum(a != b for a, b in pairwise(hashes)),
                                   after_last_latch=sum(t > latches[-1].us for t in times) if latches else None,
                                   requested_interval_ms=recording.get("interval_ms"),
                                   recorded_raw=recording.get("raw"),
                                   recorded_compressed=recording.get("compressed"))
    source = load(directory, "cluster-source.json")
    if source is not None:
        # A capture can be offered many times and a new capture can repeat the pixels.
        video = [s for s in source if "video_capture" in s]
        seen = {(s["instance"], s["video_capture"]) for s in video}
        out["video_acquisitions"] = dict(observed=len(seen), distinct_sha256=len({s["video_sha256"] for s in video}))
    capture = load(directory, "capture.json", {})
    if dma := capture.get("dma"):
        n, span = dma["count"], dma.get("span_us")
        out["csi_dma"] = dict(count=n, verified=capture.get("verified_dma"), span_us=span,
                              hz_host=(n - 1) * 1e6 / span if n > 1 and span else None)
    return out


def observation_end(directory, resources):
    """A closed failure can lack an observation deadline. Never invent one."""
    ends = [t for t, event in load(directory, "host.json", []) if event == "observation.end"]
    if len(ends) == 1:
        return ends[0]
    if ends:
        raise ValueError("Multiple observation ends")
    # The monitor writes its final summary on errors and timeouts too.
    if resources and resources.get("end_us") and resources.get("result") in ("closed", "error", "timeout"):
        return None
    trace = directory / "lifecycle.trace"
    if trace.is_file():
        with trace.open("rb") as stream:
            stream.seek(max(0, trace.stat().st_size - 128))
            if re.search(rb"\nend \d+\n\Z", stream.read()):
                return None
    raise ValueError("Missing recording closure")


def count_checkpoints(log, mode):
    """Bind each sampled RGB result to the next completed A1 read, including boot."""
    if __package__:
        from . import scanout
    else:
        import scanout

    if mode not in ("off", "use", "verify"):
        raise ValueError("Unknown scan-count mode")
    code, label = (b"1", b"avx2-verified") if mode == "verify" else (b"2", b"avx2-used")
    pattern = re.compile(rb"APL scancount mode=" + code + rb" scans=(\d{1,20}) frame=(\d{1,10}) "
                         rb"result=" + label + rb" different=(\d{1,7}) changed=([01]) avx2_us=(\d{1,19})\n")
    reads = changes = nonuniform = 0
    marker = presented = known = None
    with retention.reader(log) as stream:
        for line, text in enumerate(stream, 1):
            if b"APL scancount" in text:
                match = pattern.fullmatch(text)
                if mode == "off" or marker or presented is not None or not match:
                    raise ValueError(f"Unexpected or invalid scancount result at qemu.log:{line}")
                marker = dict(zip(("scans", "frame", "different", "changed", "avx2_us"), map(int, match.groups())))
                marker["log_line"] = line
            elif text.startswith(b"APL present "):
                presented = timebase.number(scanout._fields(text), b"different")
            elif text.startswith(b"APL scan ticks="):
                row = scanout._fields(text)
                n, changed, varied = (timebase.number(row, k) for k in (b"reads", b"changes", b"nonuniform"))
                expected = mode != "off" and (n <= 2 or n % 1024 == 0)
                if (n != reads + 1 or changed - changes not in (0, 1) or varied - nonuniform not in (0, 1)
                        or bool(marker) != expected
                        or marker and (marker["scans"] != n or marker["changed"] != changed - changes)):
                    raise ValueError(f"Inconsistent scancount checkpoint at qemu.log:{line}")
                # Until an RGB change, an earlier presentation still fixes the spatial count.
                if changed != changes:
                    known = None
                for different in (presented, marker and marker["different"]):
                    if different is not None:
                        if (different >= 1920 * 720 or bool(different) != varied - nonuniform
                                or known is not None and different != known):
                            raise ValueError(f"Inconsistent RGB count at qemu.log:{line}")
                        known = different
                yield line, n, marker
                reads, changes, nonuniform = n, changed, varied
                marker = presented = None
    if marker or presented is not None:
        raise ValueError("Missing final scan checkpoint")


def count_evidence(directory, mode, report):
    """Require one timed read per checkpoint. Never mix thread CPU with elapsed phases."""
    if __package__:
        from . import scan_cost
    else:
        import scan_cost

    if mode not in ("off", "use", "verify"):
        raise ValueError("Expected an explicit scan_count mode")
    log = directory / "qemu.log"
    rows, scans, headers, divisor = scan_cost.read_log(log)
    launch, = (t for t, event in load(directory, "host.json") if event == "qemu.launch")
    end = report["observation_end_host_us"]
    if (headers != 1 or divisor != report["clock"]["divisor"] or not scans or not end
            or not launch <= rows[0]["start_us"] < end):
        raise ValueError("Expected one closed scan-cost epoch with the recorded divisor")
    visible = {p["frame"]: p for p in scan_cost.presentations(log, launch, end) if p["crc32"] is not None}
    a1 = report["a1"]
    if len(visible) != a1["verified"] or len(visible) < 2 or not visible.keys() <= scans.keys():
        raise ValueError("Incomplete A1 scan-cost coverage")
    first, last = next(iter(visible)), next(reversed(visible))
    timed = [r for r in rows if r["read_us"] is not None]
    if len(timed) != len(scans) or len(timed) != report["scans"]["archived_reads"]:
        raise ValueError("Incomplete scan-cost reads or inconsistent scanout archive")
    window, samples = [], []
    previous = previous_line = 0
    for row, (frame, point), (line, n, marker) in zip(timed, scans.items(), count_checkpoints(log, mode), strict=True):
        if (row["frame_before"] != previous or row["frame"] != frame or point["ticks"] != n
                or not previous_line < line == point["log_line"] < row["log_line"] or row["write_failed"]
                or any(row[k] is None for k in ("dma_us", "snapshot_us", "checkpoint_us", "cpu_us"))):
            raise ValueError(f"Inconsistent A1 read or cost at frame {frame}")
        # A skipped verification has no duration. A write is already inside snapshot_us.
        other = row["read_us"] - row["dma_us"] - (row["verify_us"] or 0) - row["snapshot_us"]
        if marker:
            if marker["frame"] != frame or marker["log_line"] <= previous_line or marker["avx2_us"] > other:
                raise ValueError(f"Unmatched AVX2 timing at frame {frame}")
            samples.append(marker)
        if frame in visible:
            p = visible[frame]
            start = row["start_us"] + row["read_offset_us"]
            if (not row["flip_pending"] or row["verify_us"] is None or p["tick"] != n
                    or p["latch"] != point["latches"] or not previous_line < p["present_line"] < line
                    or not start <= p["us"] <= start + row["read_us"] or row["end_us"] > end):
                raise ValueError(f"Unmatched visible A1 cost at frame {frame}")
        if first < frame <= last:
            row["read_other_us"] = other
            window.append(row)
        previous, previous_line = frame, row["log_line"]
    if len(window) != report["scans"]["visible_ticks"]:
        raise ValueError("Incomplete A1 cost window")

    def summary(group):
        return {key: distribution(r[key] for r in group if r[key] is not None)
                for key in ("cpu_us", "scan_us", "read_us", "dma_us", "verify_us", "snapshot_us",
                            "write_us", "read_other_us")}

    plain = [r for r in window if r["verify_us"] is None and r["write_us"] is None]
    status = {"off": "OFF", "verify": "VERIFIED", "use": "ACTIVE"}[mode]
    return dict(status=status, mode=mode, reads=len(timed), records=len(samples),
                samples=samples, avx2_us=distribution(s["avx2_us"] for s in samples if first < s["frame"] <= last),
                first_frame_excluded=first, last_frame_included=last,
                cpu_pct=100 * sum(r["cpu_us"] for r in window) / a1["span_us"],
                window=summary(window), no_verify_or_write=summary(plain))


def measure(directory, *, count_abba=False):
    directory = Path(directory)
    if not directory.is_dir():
        raise FileNotFoundError("Recording directory not found")
    resources = load(directory, "resources.json")
    end = observation_end(directory, resources)
    clock = timebase.measure(directory)
    display = clock["a1"]
    pixel_records, serial_records, memo_records = [], [], []
    latches, costs, issues = profile(directory / "qemu.log", pixel_records, serial_records, memo_records)
    scan = load(directory, "scanout.json", {})
    if scan and (scan["valid"] != len(latches) or scan["presented"] != display["visible"]):
        issues["scanout_disagrees"] += 1
    if display["verified"] != len(latches):
        issues["timebase_disagrees"] += 1
    invalid = (display["status"] == "INVALID" or issues["unmatched_proof"] or issues["invalid_proof"]
               or issues["invalid_present"] or issues["timebase_disagrees"])
    if invalid:
        latches = []
    a1 = dict(cadence([p.us for p in latches], end), visible=display["visible"], verified=len(latches),
              discontinuities=sum(not adjacent(a, b) for a, b in pairwise(latches)),
              dma_pages=len(latches) * 1350, first_latch=latches[0].latch if latches else None,
              last_latch=latches[-1].latch if latches else None,
              archived_continuous=scan.get("continuous_a1"), distinct_crc=len({p.crc for p in latches}),
              crc_changes=sum(a.crc != b.crc for a, b in pairwise(latches) if adjacent(a, b)),
              tail_us=end - latches[-1].us if end and latches and latches[-1].us <= end else None,
              after_end=sum(p.us > end for p in latches) if end else None, fastest=fastest(latches))
    if invalid:
        a1["status"] = "INVALID"
    elif len(latches) != display["visible"]:
        a1["status"] = "PARTIAL"
    clock_report = dict(divisor=clock["clock_divisor"], legacy_default=clock["legacy_default"],
                        expected_virtual_per_host=clock["expected_virtual_per_host"],
                        status=clock["status"], issues=clock["issues"],
                        a1_timebase_status=display["status"], interpolation=display.get("virtual_interpolation"),
                        a1_virtual_s=display.get("virtual_s") if display["status"] == "PASS" else None,
                        a1_hz_virtual=display["fps_virtual"] if display["status"] == "PASS" else None)
    for name in ("kss", "csi", "tsc"):
        clock_report[name] = {k: clock[name][k] for k in ("status", "stability_status", "time_source",
                                                         "samples", "virtual_per_host") if k in clock[name]}
    experiment = load(directory, "experiment.json", {}).get("args", {})
    context = {k: experiment[k] for k in ("profile", "accel", "workers", "memo", "observer", "attach",
                                          "manager_trace", "app_trace", "resume_us", "csi", "pixel8", "serial8",
                                          "scan_poll_ms", "a1_compression", "scan_store", "scan_preallocate", "capture_ms",
                                          "confirm_plane", "settings_ms", "clock", "italian", "duration",
                                          "timing", "loader_affinity", "small_draws", "scan_cost",
                                          "nochain_ack") if k in experiment}
    scenario = load(directory, "scenario.json", {})
    runtime = load(directory, "run.json", {})
    hashes = runtime.get("sha256", {})
    mode, command = experiment.get("pixel8"), runtime.get("command", [])
    parallel = {}
    pixel8 = pixel8_evidence(mode, command, pixel_records, issues, costs, latches, markers=parallel)
    if experiment.get("serial8") == "True" and experiment.get("profile") != SERIAL_PROFILE:
        issues["serial8_profile"] += 1
    serial8 = vector_evidence("serial8", mode, command, serial_records, issues, costs, latches,
                              enabled=experiment.get("serial8"), parallel=parallel)
    serial8["sampled_nonparallel"] = nonparallel_sample(costs) if not issues.get("invalid_cost") else None
    context.update(x86_sha256=hashes.get("qemu-system-x86_64"),
                   scenario=scenario.get("scenario"), scenario_status=scenario.get("status"),
                   rendering_passed=load(directory, "rendering.json", {}).get("passed"))
    scans = dict(last=display["scan_last"], archived_reads=scan.get("last", {}).get("reads"),
                 archived_captures=len(scan["captures"]) if "captures" in scan else None,
                 visible_ticks=display.get("ticks"),
                 visible_missed=display.get("missed"), hz_host=display.get("scan_hz_host"),
                 periods_hz_host=display.get("periods_hz_host"))
    report = dict(run=directory.name, context=context, observation_end_host_us=end, issues=issues, pixel8=pixel8,
                  serial8=serial8, clock=clock_report, render=render(directory), a1=a1, scans=scans,
                  **outputs(directory, latches, end),
                  cpu=cpu(resources, directory, latches), gpu=gpu(latches, costs, issues))
    report["gpu"]["memo"] = memo_evidence(experiment.get("memo"), memo_records, issues)
    if count_abba:
        context["scan_count"] = experiment.get("scan_count")
        if context["scan_count"] not in ABBA_MODES:
            raise ValueError("Count trial requires scan_count off or use")
        report["scan_count"] = count_evidence(directory, context["scan_count"], report)
    return report


def comparison(reference, candidate):
    if (reference["context"].get("accel") or "tcg") != (candidate["context"].get("accel") or "tcg"):
        raise ValueError("TCG and KVM runs are not comparable")

    def rates(report):
        rates = {k: (report[k] or {}).get("hz_host")
                 for k in ("render", "a1", "scans", "plane_samples", "publications", "csi_dma")}
        return dict(rates, fastest=(report["a1"]["fastest"] or {}).get("hz_host"))

    def x86(report):
        processes = [p for p in report["cpu"].get("processes", []) if p["exe"] == "qemu-system-x86_64"]
        if len(processes) == 1:
            return dict(total=processes[0]["cpu_pct"], **processes[0]["group_cpu_pct"])
        return {}

    def differences(left, right):
        return {k: round(right[k] - left[k], 9) if left.get(k) is not None and right.get(k) is not None else None
                for k in sorted(left.keys() | right.keys())}

    return dict(reference=reference["run"], candidate=candidate["run"],
                delta_hz_host=differences(rates(reference), rates(candidate)),
                delta_x86_cpu_percentage_points=differences(x86(reference), x86(candidate)),
                same_clock_divisor=reference["clock"]["divisor"] == candidate["clock"]["divisor"],
                different_context=[k for k in sorted(reference["context"].keys() | candidate["context"].keys())
                                   if reference["context"].get(k) != candidate["context"].get(k)])


def trial_command(experiment, run, clock, *, serial8=False, count_abba=False, count_verify=False):
    """Keep the effective QEMU line, ignoring only the mode and private tmpfs directory name."""
    args, opts, argv = experiment["args"], run["options"], run["command"]
    divisor = int(args["clock_divisor"])
    if (clock["divisor"] != divisor or clock["legacy_default"] or clock["issues"]
            or clock["status"] not in ("PASS", "INCOMPLETE") or clock["a1_timebase_status"] != "PASS"
            or clock["kss"]["status"] != "PASS" or clock["csi"]["status"] != "PASS"
            or clock["tsc"].get("stability_status") != "PASS"
            or clock["tsc"]["status"] not in ("PASS", "INCOMPLETE")):
        raise ValueError("Inconsistent clock evidence")
    if (argv.count("-accel") != 1 or args["accel"] != "tcg"
            or argv[argv.index("-accel") + 1] != f"tcg,thread=multi,x-lab-divisor={divisor}"):
        raise ValueError("Clock options disagree with the accelerator")
    executable = "qemu-system-x86_64"
    if not re.fullmatch(r"[a-z0-9-]+", args["profile"]):
        raise ValueError("Invalid trial profile")
    binary = RUNS.parent / "bin" / args["profile"] / executable
    if (argv[0] != opts["qemu"] or Path(argv[0]).parts[-3:] != ("bin", args["profile"], executable)
            or binary.is_symlink() or not binary.is_file()):
        raise ValueError("Missing or inconsistent installed x86 binary")
    with binary.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != run["sha256"][executable]:
            raise ValueError("Installed binary differs from the recorded x86 build")
    devices = [i for i, v in enumerate(argv) if v.startswith("apollo-500,")]
    if len(devices) != 1 or not devices[0] or argv[devices[0]-1] != "-device":
        raise ValueError("Expected one GPU device")
    index = devices[0]
    fields = argv[index].split(",")[1:]
    params = dict(v.split("=", 1) for v in fields)
    if (len(params) != len(fields) or params.get("x-raster-workers") != args["workers"]
            or opts["raster_workers"] != args["workers"]
            or params.get("x-memo-mode") != {"off": None, "verify": "1", "use": "2"}[args["memo"]]
            or params.get("x-pixel8") != {"off": None, "use": "2"}[args["pixel8"]]):
        raise ValueError("GPU options disagree with the trial")
    if count_abba or count_verify:
        modes = {"verify": "1"} if count_verify else {"off": "0", "use": "2"}
        if (args["profile"] != COUNT_PROFILE or args["pixel8"] != "use"
                or args["scan_cost"] != "True" or args["confirm_plane"] != "True"
                or args["scan_store"] not in ("disk", "tmpfs")
                or any(args.get(k, "False") != "False" for k in ("scan_mmio", "serial8", "scan_compare"))
                or "x-serial8" in params or "x-scan-compare" in params
                or any(params.get(k) != "on" for k in ("x-scan-cost", "x-scan-each", "x-live-frame", "x-verify-plane"))
                or args["scan_count"] not in modes or params.get("x-scan-count") != modes[args["scan_count"]]):
            raise ValueError("Expected scan-cost, x-pixel8=2 and the requested x-scan-count mode")
    elif serial8:
        if (args["profile"] != SERIAL_PROFILE or args["pixel8"] != "use"
                or args.get("serial8") not in ("True", "False")
                or params.get("x-serial8") != ("on" if args["serial8"] == "True" else None)):
            raise ValueError("Serial trial requires x-pixel8=2 and matching serial8 flags")
    elif args.get("serial8", "False") != "False" or "x-serial8" in params:
        raise ValueError("Unexpected serial8 in pixel8 trial")
    if args.get("scan_store") == "tmpfs":
        if not re.fullmatch(r"/dev/shm/a3-card-[a-z0-9_]+/scan", params.get("x-frame-dir", "")):
            raise ValueError("Unexpected frame directory")
        params["x-frame-dir"] = "/dev/shm/a3-card-*/scan"
    elif "x-frame-dir" in params:
        raise ValueError("Undeclared frame directory")
    if count_abba or count_verify:
        del params["x-scan-count"]
    else:
        params.pop("x-serial8" if serial8 else "x-pixel8", None)
    return [*argv[:index], params, *argv[index+1:]]


def verify_count(directory):
    """Keep the scalar cross-check separate from timed off/use trials."""
    if __package__:
        from . import transition
    else:
        import transition

    retention.check_run(directory)
    before = transition.snapshot(directory)
    experiment, run = load(directory, "experiment.json"), load(directory, "run.json")
    if experiment["args"].get("scan_count") != "verify":
        raise ValueError("Expected a recording made with --scan-count verify")
    report = measure(directory)
    if (experiment["args"]["name"] != directory.name or run["options"]["name"] != directory.name
            or report["run"] != directory.name or not report["observation_end_host_us"]
            or (directory.parent.parent / (directory.name + ".exit")).read_text().strip() != "0"
            or report["issues"]
            or report["a1"]["status"] != "MEASURED" or not report["a1"]["archived_continuous"]):
        raise ValueError("Need one completed count verification with continuous A1 evidence")
    if report["pixel8"]["status"] != "ACTIVE":
        raise ValueError("Count verification requires active pixel8 evidence")
    trial_command(experiment, run, report["clock"], count_verify=True)
    report["scan_count"] = count_evidence(directory, "verify", report)
    report["context"]["scan_count"] = "verify"
    if before != transition.snapshot(directory):
        raise ValueError("Recording changed during count verification")
    return report


def motion_states(verified):
    """Collapse only adjacent equal rasters in each command window, keeping latch identities."""
    frames = sorted((p["latch"], p["us"], f["sha256"], f["file"])
                    for f in verified["frames"] for p in f["presentations"])
    if len(frames) != verified["verified_latches"] or any(
            a[0] >= b[0] or a[1] >= b[1] for a, b in pairwise(frames)):
        raise ValueError("Inconsistent motion order")
    result = []
    for cmd in verified["commands"]:
        states = []
        for latch, timestamp, digest, filename in frames:
            if not cmd["issued_us"] <= timestamp < cmd["window_end_us"]:
                continue
            if states and digest == states[-1]["sha256"] and latch == states[-1]["last"] + 1:
                states[-1]["last"] = latch
            else:
                states.append(dict(first=latch, last=latch, sha256=digest, file=filename))
        result.append(states)
    return result


def compare_motion(left, right, first, second):
    """Compare by ordinal state only. Never remove differing areas or search for a better alignment."""
    import numpy as np
    if __package__:
        from . import capture
    else:
        import capture

    def raster(path, item):
        data = capture.decode(path / item["file"])
        if hashlib.sha256(data).hexdigest() != item["sha256"]:
            raise ValueError("Motion image changed")
        return np.frombuffer(data, dtype="<u4").reshape(720, 1920)

    report = []
    for seq, (a, b) in enumerate(zip(first, second, strict=True), 1):
        row = dict(seq=seq, counts=[len(a), len(b)], same_bytes=None, differences=[])
        report.append(row)
        if not a or len(a) != len(b):
            continue
        for i, (x, y) in enumerate(zip(a, b), 1):
            if x["sha256"] == y["sha256"]:
                continue
            xor = raster(left, x) ^ raster(right, y)
            yy, xx = np.nonzero(xor & 0xFFFFFF)
            bbox = [int(xx.min()), int(yy.min()), int(xx.max()), int(yy.max())] if len(xx) else None
            row["differences"].append(dict(ordinal=i, first_latches=[x["first"], y["first"]],
                                           rgb_pixels=len(xx), changed_words=int(np.count_nonzero(xor)),
                                           rgb_bounds_inclusive=bbox))
        row["same_bytes"] = len(a) - len(row["differences"])
    return dict(reference=left.name, candidate=right.name, commands=report)


def pixel8_abba(paths, reports, *, serial8=False, count_abba=False):
    """Validate one off/use/use/off experiment with settled, static instrument states."""
    if __package__:
        from . import proof, transition
    else:
        import proof
        import transition

    def require(condition, reason):
        if not condition:
            raise ValueError(reason)

    require(len(paths) == len(reports) == 4 and len({p.resolve() for p in paths}) == 4, "Need four runs")
    axis = "scan_count" if count_abba else "serial8" if serial8 else "pixel8"
    require([r[axis]["status"] for r in reports] == ["OFF", "ACTIVE", "ACTIVE", "OFF"],
            f"Expected off/use/use/off {axis} device evidence")
    if serial8 or count_abba:
        trial = "Count" if count_abba else "Serial"
        require(all(r["pixel8"]["status"] == "ACTIVE" for r in reports),
                f"{trial} trial requires active parallel SIMD throughout")
    baseline = hashes = None
    last_end = 0
    details, rates, changed, motions, stamps = [], defaultdict(list), set(), [], []
    runtime = {"lab/" + n for n in ("start", "arm.py", "run.py", "bench.py", "boot.py", "browser.py",
                                    "capture.py", "drive.py", "screen.py", "vehicle.py", "resources.py",
                                    "retention.py", "transport.py", "ecu.py", "ui/lab.js")}
    for path, report in zip(paths, reports):
        before = transition.snapshot(path)
        stamps.append(before)
        name = path.name
        require(report["run"] == name and not report["issues"], f"{name}: inconsistent log")
        require((path.parent.parent / (name + ".exit")).read_text().strip() == "0",
                f"{name}: unsuccessful launcher")
        experiment = load(path, "experiment.json")
        run = load(path, "run.json")
        args, opts = experiment["args"], run["options"]
        drive = load(path, "scenario.json")
        require(args["name"] == opts["name"] == drive["parameters"]["run"] == name and
                drive["status"] == "delivered" and drive["scenario"] in ("step", "P57", "scale", "rpm"),
                f"{name}: wrong recording or scenario")
        start, end = load(path, "x86.json")["host_us"], report["observation_end_host_us"]
        require(end and last_end < start < end, f"{name}: out of order or incomplete")
        last_end = end
        require(report["a1"]["status"] == "MEASURED" and report["a1"]["archived_continuous"]
                and report["render"]["status"] == "MEASURED", f"{name}: incomplete cadence")
        active = len(details) in (1, 2)
        require(args[axis] == (str(active) if serial8 else ABBA_MODES[len(details)]),
                f"{name}: wrong {axis} mode")
        config = dict(args={k: v for k, v in args.items() if k not in ("name", "variable", axis)},
                      command=trial_command(experiment, run, report["clock"], serial8=serial8, count_abba=count_abba),
                      options={k: v for k, v in opts.items() if k != "name"}, artifacts=run["sha256"],
                      plan=drive["plan"], schedule={k: v for k, v in drive["parameters"].items() if k != "run"})
        if count_abba:
            config.update(machine=experiment["machine"], scenario=drive["scenario"])
        if baseline is None:
            baseline, hashes = config, experiment["code"]
        require(config == baseline, f"{name}: changed configuration, inputs or binaries")
        code = experiment["code"]
        changed.update(k for k in code.keys() | hashes.keys() if code.get(k) != hashes.get(k))
        require(runtime <= code.keys() and not changed & runtime, f"{name}: runtime changed")
        verified = proof.analyze(path)
        if count_abba:
            require(verified["passed"], f"{name}: unverified commands or A1 publications")
        require(verified["verified_latches"] + len(verified["unverified_latches"]) == report["a1"]["verified"] and
                len(verified["commands"]) == len(drive["plan"]) > 0, f"{name}: unexpected coverage")
        states = []
        for i, (cmd, target) in enumerate(zip(verified["commands"], drive["plan"]), 1):
            expected = dict(kmh=target["speed_kmh"], rpm=target["tach_rpm"])
            require(cmd["seq"] == i and cmd["expected"] == expected, f"{name}: unexpected command {i}")
            terminal = cmd["terminal"]
            state = terminal.get("last", {}) if terminal["stable"] else {}
            if count_abba:
                require(state.get("sha256"), f"{name}: missing stable terminal for command {i}")
            first = cmd.get("first_correct") or {}
            states.append(dict(seq=i, target=expected, motion=cmd["passed"], terminal=terminal["status"],
                               terminal_images=terminal.get("distinct_images"),
                               first_correct_latch=first.get("latch"), first_correct_sha256=first.get("sha256"),
                               terminal_latch=state.get("latch"), terminal_sha256=state.get("sha256"),
                               command_to_ack_us=cmd.get("issued_to_ack_us"),
                               ack_to_first_correct_us=first.get("ack_to_latch_us"),
                               command_to_first_correct_us=first.get("issued_to_latch_us")))
        details.append(dict(run=name, states=states, inputs_verified=verified["passed"],
                            missing_publications=len(verified["unverified_latches"])))
        motions.append(None if verified["unverified_latches"] else motion_states(verified))
        for key in ("render", "a1", "plane_samples", "publications", "csi_dma"):
            rates[key].append((report[key] or {}).get("hz_host"))
        rates["x86_cpu_pct"].append((report["cpu"].get("x86_between_latches") or {}).get("cpu_pct"))

    def paired(values):
        summary = dict(values=values)
        if all(v is not None for v in values):
            a, b, c, d = values
            summary.update(off_mean=(a + d) / 2, use_mean=(b + c) / 2,
                           differences=[b - a, c - d], mean_difference=((b - a) + (c - d)) / 2)
        return summary

    comparisons = []
    for row in zip(*(x["states"] for x in details)):
        digests = {x["terminal_sha256"] for x in row}
        if count_abba:
            require(len(digests) == 1, f"Different final pixels for command {row[0]['seq']}")
        comparisons.append(dict(seq=row[0]["seq"], all_motion=all(x["motion"] for x in row),
                                same_final_bytes=None if None in digests else len(digests) == 1))
    motion = [compare_motion(paths[i], paths[j], motions[i], motions[j])
              for i, j in ((0, 1), (3, 2), (0, 3), (1, 2)) if motions[i] and motions[j]]
    for path, before in zip(paths, stamps):
        require(before == transition.snapshot(path), f"{path.name}: recordings changed")
    result = dict(order=[p.name for p in paths], x86_sha256=baseline["artifacts"]["qemu-system-x86_64"],
                  code_differences=sorted(changed), rates={k: paired(v) for k, v in rates.items()},
                  commands=comparisons, details=details, motion=motion,
                  alignment="All verified A1 states from issue to the next command. Adjacent duplicates "
                            "collapsed. Compare equal-length windows by ordinal, not timestamp. "
                            "Pairs with missing publications are omitted.",
                  scope="Host rates in Hz except CPU %. Equal weight per run. No confidence interval. "
                        "Null means unverified. A final match does not establish a continuous transition, "
                        "pixel equality during motion or absence of firmware faults.")
    if count_abba:
        counts = [r["scan_count"] for r in reports]
        costs = dict(cpu_pct=paired([c["cpu_pct"] for c in counts]))
        for group in ("window", "no_verify_or_write"):
            costs[group] = {f"{stat}_{key}": paired([(c[group][key] or {}).get(stat) for c in counts])
                            for key in ("cpu_us", "scan_us", "dma_us", "read_other_us") for stat in ("mean", "median")}
        result["rates"]["scans"] = paired([r["scans"]["hz_host"] for r in reports])
        result.update(variable=axis, pixel8="use", scan_cost=True, scan_count=list(ABBA_MODES), costs=costs)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("run", nargs="+", help="Closed x86 recording ID or directory, reference first")
    trial = parser.add_mutually_exclusive_group()
    trial.add_argument("--pixel8-abba", action="store_true", help="Require a matched off/use/use/off trial")
    trial.add_argument("--serial8-abba", action="store_true",
                       help="Require matched serial8 off/on/on/off with x-pixel8=2 throughout")
    trial.add_argument("--count-abba", action="store_true",
                       help="Require matched scan-count off/use/use/off with scan-cost and x-pixel8=2 throughout")
    trial.add_argument("--count-verify", action="store_true",
                       help="Check one scan-count verify run against scalar RGB counts and change flags")
    parser.add_argument("--runs", type=Path, default=RUNS, help="Directory holding the Linux recordings")
    args = parser.parse_args()
    if args.count_verify and len(args.run) != 1:
        parser.error("--count-verify requires one recording")
    reports, errors, comparisons, paths = [], [], [], []
    reference = None
    for i, name in enumerate(args.run):
        path = args.runs / name if re.fullmatch(r"L\d{3,5}", name) else Path(name)
        paths.append(path)
        try:
            report = verify_count(path) if args.count_verify else measure(path, count_abba=args.count_abba)
            reports.append(report)
            if i == 0:
                reference = report
            elif reference is not None:
                comparisons.append(comparison(reference, report))
        except (OSError, ValueError, KeyError, TypeError, IndexError) as error:
            errors.append(dict(run=path.name, error=str(error)))
    notes = dict(clock="Host CLOCK_MONOTONIC. Only clock.* reports virtual time. Null means unavailable.",
                 cadence="hz_host uses (N-1) / first-to-last host seconds per stream. Inclusive p95 and p99. "
                         "hz_through_end extends the denominator from the first event through observation.end. "
                         "Minima use complete sliding host windows (t, t + duration] including any observed silent tail. "
                         "Render counts successful render.result up to observation.end.",
                 a1="Whole log, nonuniform verified latches including redraws. "
                    "Fastest selects >=232 consecutive latches with advancing draw and fragment counters.",
                 scans="Tick deltas between visible latches. Periods include missed ticks. Last includes boot.",
                 capture="Plane samples are state observations. Published metadata may repeat pixels. "
                         "Video acquisitions count distinct captures observed in CSI offers. Browser FPS unknown.",
                 cpu="100% = one logical CPU. Groups share process measured time including idle and boot. "
                     "Gen9 helpers exclude the caller, which also rasterizes. The A1 window weights rounded "
                     "thread loads by complete sampling intervals between the first and last verified latch. "
                     "thread_accounting flags single-thread deltas that exceed the interval even after allowing "
                     "for rounding and sampling time, bounded by the longest pass and the next sample. "
                     "Totals retain the original deltas. A zero sample "
                     "alone cannot establish that a thread was idle.",
                 gpu="Periodic draw samples cover positions 1..256 per 4096 in the whole log. "
                     "million_fragments_per_host_s is the legacy alias for million_presented_fragments_per_host_s. "
                     "Both include reused fragments. Only memo use skips rasterization. "
                     "Scene costs require consecutive target-aligned latches, all draws, matching fragment "
                     "delta and cost within the gap. Only groups with completed samples are listed. Groups use "
                     "draw count and unchanged CRC or a CRC transition. No extrapolation.",
                 timing="render_us includes worker waits. close_us is separate. Both measure elapsed host time.",
                 pixel8="Cumulative minimum at the last valid SIMD marker. Only verify compares scalar output. "
                        "ACTIVE means executed, not verified. Counts include repeated pixel positions.",
                 serial8="Separate serial SIMD minima. Serial pixels at cost samples are derived only from "
                         "contiguous costs and a known fragment total. Null means no exact anchor. "
                         "A serial latch bound includes unobserved scalar work. Only verify compares output. "
                         "sampled_nonparallel counts adjacent unchanged parallel counters, including scalar "
                         "draws and zero-pixel work. It does not measure SIMD or predict a speedup.",
                 comparison="Candidate minus first run. Different scenes, builds or clocks confound attribution.")
    result = dict(method=notes, runs=reports, comparisons=comparisons, errors=errors)
    if args.count_verify:
        notes["scan_count"] = ("Mode 1 compares AVX2 with scalar RGB counts and change flags. "
                               "Require markers at reads 1, 2 and every 1024th read. "
                               "No logged mismatch, fallback or missing checkpoint is allowed. "
                               "This run is excluded from the off/use speed comparison.")
    if args.count_abba:
        notes["scan_count"] = ("One timed read per checkpoint. Costs cover (first, last] visible A1 frames. "
                               "cpu_us is thread CPU for the whole callback. cpu_pct is its sum / A1 span * 100. "
                               "read_other_us is elapsed read minus DMA, verification and snapshot, including RGB "
                               "counting and other work. avx2_us is elapsed time for sampled calls in this window. "
                               "The raw sample list includes boot. "
                               "ACTIVE means used, without scalar replay. Differences are use minus off.")
    if (args.pixel8_abba or args.serial8_abba or args.count_abba) and not errors:
        try:
            result["abba"] = pixel8_abba(paths, reports, serial8=args.serial8_abba, count_abba=args.count_abba)
            if args.serial8_abba:
                result["abba"].update(variable="serial8", pixel8="use", serial8=[False, True, True, False])
        except (OSError, ValueError, KeyError, TypeError, IndexError) as error:
            errors.append(dict(run="ABBA", error=str(error)))
    print(json.dumps(result, indent=2, allow_nan=False))
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
