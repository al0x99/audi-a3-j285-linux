"""Compare two successive BrowserFpk inputs to SW0088 A1, offline.

Use a closed Linux run ID or directory. Without --latches, rank adjacent
eligible latches by joint RGB hits on D and run the controls on the winner.
D requires an absolute channel change >=32. E also requires an orthogonal
edge >=32 in either input. Both phases must match exactly, including black.
Selection by score is exploratory. Repeat with predetermined latches to test
a hypothesis. Neither the F5 thresholds nor K28 identify multimedia content.
All times are host CLOCK_MONOTONIC microseconds relative to origin_us.
Exit codes are 0 for measured, 1 for no eligible pair and 2 for invalid data.
On incomplete publication coverage, local pairs are diagnostic only.
"""
import argparse
from bisect import bisect_right
from collections import Counter
from functools import lru_cache
import json
from pathlib import Path
import re

import numpy as np

if __package__:
    from . import retention, video_audit as va
else:
    import retention
    import video_audit as va


RUNS = Path(__file__).resolve().parents[1] / ".local-mmi/linux/runs"
WIDTH, HEIGHT = 1920, 720
UART = ("MMI UART sampled", "J285 UART sampled")


def snapshot(root):
    return {path: retention.stamp(info) for path, info in retention.snapshot(root).items()}


def recording(root, report):
    """Replay the actual queue, including wrappers with no video payload."""
    def load(name):
        with retention.reader(root / (name + ".json")) as stream:
            return json.load(stream)

    run, experiment = load("run"), load("experiment")["args"]
    options = run["options"]
    va.check(root.name == options["name"] == experiment["name"] and options["csi_input"] == "live"
             and options["csi_bgrx"] == options["csi_video"] == "True", "Expected live BGRX video")
    cap, comp, render, host = map(load, ("capture", "composite", "rendering", "host"))
    va.check(cap["complete"] is render["complete"] is True and load("browser")["running"] is False
             and all(r["clock"] == "CLOCK_MONOTONIC" for r in (cap, comp, render)), "Unclosed recording")
    timeline = retention.timeline(root)
    stop, = [t for t, name in host if name == "observation.end"]
    end, = [e["us"] for e in timeline if e["name"] == "observation.end"]
    origin = stop - end
    with retention.reader(root / "lifecycle.trace") as stream:
        va.check(stream.readline().split()[:2] == [b"origin", str(origin).encode()], "Clock mismatch")
        stream.seek(-128, 2)
        va.check(int(stream.read().splitlines()[-1].split()[1]) >= stop, "Early lifecycle end")
    va.check(all(a["us"] <= b["us"] for a, b in zip(timeline, timeline[1:])), "Unordered timeline")
    uart = [(t - origin, name) for t, name in host if origin <= t <= stop and name.startswith(UART)]
    va.check(uart == [(e["us"], e["name"]) for e in timeline if 0 <= e["us"] <= end
                      and e["name"].startswith(UART)], "UART logs disagree")
    events = va.index_events(timeline, load("totals"), end)
    va.corroborate(root, events, origin, end)
    offers, archive, rec = load("cluster-source"), root / "cluster-bands.rgbx.gz", load("csi-recording")
    va.check(rec["verified"] is True and va.verify_bands(archive, offers) == rec["bands"]
             and archive.stat().st_size == rec["band_bytes"], "Invalid band recording")
    source, _ = va.sources(root, [s for s in offers if s["sent_us"] <= stop], "live", True)
    records = va.ordered(cap["records"], "n")
    received, pairs, wrappers, rejected, pending = va.replay(
        (e for e in timeline if 0 <= e["us"] <= end), source, records, origin)
    del timeline
    paired = va.ordered((r for r in records.values() if r.get("bands_valid")), "seq")
    va.check(not rejected and pairs == paired.keys() and pending == cap.get("open_dequeue")
             and len(pairs) == cap["decoded"]["count"] == len(records) == len(events["ipu.frame"])
             and len(wrappers) == len(events["lvds.texture.result"]) == len(events["lvds.texture"])
             and len(received) == cap["verified_dma"] and len(source) == cap["producer"]["count"]
             and len(events["csi.start"]) == cap["starts"], "Incomplete CSI or wrapper coverage")
    issues, rasters = report["issues"], {}
    report.update(origin_us=origin, end_us=end, reported={
        "k28_composite": comp["passed"], "rendering": render["passed"], "capture": cap["passed"]},
        dma=len(received), wrappers=len(wrappers), open_dequeue=bool(pending))
    summary, verified, planes = va.scanout(root, events, load("published"), load("planes"), origin, end, issues)
    report["a1"] = summary
    for prefix in ("input", "csi"):
        for suffix in va.RASTER_SUFFIXES:
            for path in sorted(root.glob(f"{prefix}-*{suffix}")):
                va.index_raster(path, rasters, issues)
    refs = {n for n, s in source.items() if s.get("video_id")}
    saved = {n for n in refs if source[n]["video_sha256"] in rasters
             and rasters[source[n]["video_sha256"]][1] == source[n]["video_crc32"]}
    fresh = {n for n in refs & received.keys() if source[n]["video_host_us"] >= origin + received[n]}
    va.check(refs == saved and len(refs & received.keys()) == cap["video_dma"]
             and Counter(source[n]["video_sha256"] for n in refs & received.keys()) == cap["raster_counts"]
             and len(fresh & wrappers.keys()) == cap["video_fresh_with_bands_and_wrapper"],
             "Missing or inconsistent video rasters")
    report.update(video_wrappers=len(fresh & wrappers.keys()), distinct_received=len(cap["raster_counts"]))
    va.bind_session(root, load, source, report, (run, options, experiment, cap, comp, render,
                    *records.values(), *comp["activations"]), saved)
    va.check(not issues and report["session"]["bound"], "Unbound or corrupt recording")
    va.check(summary["valid_latches"] == render["dma_crc_ok"]
             == len(events["gpu.proof"]) == sum(bool(p["different"]) for p in events["gpu.present"])
             and render["a1"]["last_us"] + render["a1"]["tail_us"] == end, "Incomplete A1 evidence")
    selected, latches, bc = ownership(events, comp, verified, uart, wrappers, source, paired, fresh, report)
    if not (latches and summary["valid_latches"] == summary["distinct_latches"] == max(latches) - min(latches) + 1):
        issues.append("Incomplete A1 evidence for temporal controls")
    inputs = [(n, source[n]["video_sha256"]) for n in sorted(fresh & wrappers.keys(), key=wrappers.get)]
    return selected, latches, bc, planes, rasters, inputs


def ownership(events, comp, verified, uart, wrappers, source, paired, fresh, report):
    """Fix owners without reading any RGB scores. Deduplicate publications by latch."""
    origin, end = report["origin_us"], report["end_us"]
    requests = va.ordered(events["sync.display"], "us")
    va.check([a["request_us"] for a in comp["activations"]] ==
             [t for t, r in requests.items() if r["rsi"] == 32], "Missing Audio activation")
    contexts = {e["us"]: e["rsi"] for e in events["cluster.context"]}
    gates = va.ordered(events["media.visibility.gates"], "n")
    visible = {}
    for e in events["media.visibility.result"]:
        g = gates[e["n"]]
        enabled = e["rcx"] == 1 and (g["rdi"], g["rsi"], g["rdx"], g["rax"]) == (4, 4, 1, 1)
        visible[e["us"]] = g["us"] if enabled else None
    va.check(len(contexts) == len(events["cluster.context"]) and len(visible) == len(gates),
             "Ambiguous context or visibility timestamps")
    ct, vt = list(contexts), list(visible)

    def state(t):
        i, j = bisect_right(ct, t), bisect_right(vt, t)
        return (contexts[ct[i - 1]] if i else None, visible[vt[j - 1]] if j else None)

    latches, bc, outputs, owners = {}, set(), set(), {}
    for p in verified.values():
        k = p["latch"]
        va.check(latches.setdefault(k, p)["sha256"] == p["sha256"], "Conflicting publications")
        outputs.add(p["sha256"])
        if state(p["us"]) == (177, None):
            bc.add(k)
    uploads = sorted((t, n) for n, t in wrappers.items())
    times = [t for t, _ in uploads]
    starts = [e["us"] for e in events["csi.start"]]
    report.update(audio=[], bc_latches=len(bc))
    for a in comp["activations"]:
        start, b = a["request_us"], a["control"]
        stop = next((t for t in requests if t > start), end + 1)
        va.check(a["until_us"] == stop - 1, "Wrong Audio window")
        window = dict(request_us=start, until_us=stop - 1, eligible=0, fresh_outputs=0, confirmed_us=None)
        report["audio"].append(window)
        required = dict(control=b, context=a["context_us"], visibility=a["visible_us"],
                        MMI=a["uart_us"].get("MMI"), J285=a["uart_us"].get("J285"))
        if not all(required.values()):
            window["missing"] = [name for name, value in required.items() if not value]
            continue
        prior = next((p for p in reversed(verified.values()) if p["published_us"] < start), None)
        if not (prior and prior.items() <= b.items() and b["latch"] in bc and start - va.AGE <= b["us"]
                and state(start - 1)[0] == 177):
            window["missing"] = ["verified control"]
            report["issues"].append(f"Wrong pre-request control {b['publication_frame']} for request {start}")
            continue
        first = va.first_outputs(verified, b["us"], stop)
        v = a["visible_us"][0]
        stamps = [a["context_us"], v, *a["uart_us"].values()]
        va.check(contexts.get(a["context_us"]) == 32 and (visible.get(v) or -1) >= start
                 and start <= min(stamps) <= max(stamps) < stop, "Unconfirmed Audio context")
        confirmed = window["confirmed_us"] = max(stamps)
        for p in latches.values():
            t = p["us"]
            if not confirmed <= t <= p["published_us"] < stop:
                continue
            context, gate = state(t)
            if context != 32 or gate is None or gate < start:
                continue
            if any(not uart_valid(uart, side, a["uart_us"][side], t) for side in ("MMI", "J285")):
                continue
            i = bisect_right(times, t)
            if not i or times[i - 1] == t or (i > 1 and times[i - 2] == times[i - 1]):
                continue
            us, n = uploads[i - 1]
            s = source[n]
            if n not in fresh or s["video_screen"] == "ENTERTAINMENT_FPK_INIT":
                continue
            captured, dma = s["video_host_us"] - origin, paired[n]["dma_us"]
            if not (start <= captured <= dma <= us < t <= captured + va.AGE
                    and bisect_right(starts, captured) == bisect_right(starts, t)):
                continue
            window["eligible"] += 1
            if first[p["sha256"]] < us or s["video_sha256"] in outputs:
                continue
            window["fresh_outputs"] += 1
            owners[p["latch"]] = dict(a1=p, source=s, control=b, request_us=start,
                                      capture_us=captured, dma_us=dma, wrapper_us=us)
    return owners, latches, bc


def uart_valid(uart, side, stamp, latch):
    rows = [(t, name) for t, name in uart if stamp <= t <= latch and name.startswith(side)]
    return rows and rows[0][0] == stamp and all(re.fullmatch(side + va.UART, name) for _, name in rows)


def contrast(a, b):
    result = np.zeros(a.size, dtype=bool)
    for shift in (0, 8, 16):
        result |= np.abs(((a >> shift) & 255).astype(np.int16) - ((b >> shift) & 255).astype(np.int16)) >= 32
    return result


def changes(s0, s1):
    idx = np.flatnonzero(s0 != s1)
    return idx[contrast(s0[idx], s1[idx])]


def edges(sources, d):
    edge = np.zeros(d.size, dtype=bool)
    y, x = divmod(d, WIDTH)
    for delta, valid in ((-1, x > 0), (1, x + 1 < WIDTH), (-WIDTH, y > 0), (WIDTH, y + 1 < HEIGHT)):
        for s in sources:
            edge[valid] |= contrast(s[d[valid]], s[d[valid] + delta])
    return edge


def geometry(idx):
    y, x = divmod(idx, WIDTH)
    _, sizes = np.unique((y // 32) * (WIDTH // 32) + x // 32, return_counts=True)
    return dict(rows=np.unique(y).size, columns=np.unique(x).size, tiles_8=int((sizes >= 8).sum()),
                y_range=[int(y.min()), int(y.max())] if idx.size else None)


def score(hits, edge):
    d, e = int(hits.sum()), int((hits & edge).sum())
    return dict(D=d, E=e, score=min(d / max(1, hits.size), e / max(1, int(edge.sum()))))


def record_negative(group, row, key, ids):
    group["pairs"] += 1
    group["max_D"] = max(group["max_D"], row["D"])
    group["max_E"] = max(group["max_E"], row["E"])
    if key not in group or row["score"] > group["score"]:
        group.update(row)
        group[key] = ids


def controls(pair, sources, outputs, d, edge, latches, bc, plane, inputs, raster):
    """Keep the masks fixed. Temporal alternatives use the selected latch spacing."""
    keys = [r["a1"]["latch"] for r in pair]
    targets = [s[d] for s in sources]
    expected = [a[d] for a in outputs]

    def hits(a, b):
        return (a == targets[0]) & (b == targets[1])

    actual = hits(*expected)
    negatives = dict(reversed=score(hits(*reversed(expected)), edge),
                     frozen_first=score(hits(expected[0], expected[0]), edge),
                     frozen_last=score(hits(expected[1], expected[1]), edge))
    y, x = divmod(d, WIDTH)
    for dx, dy in ((32, 0), (-32, 0), (0, 32), (0, -32)):
        pos = ((y - dy) % HEIGHT) * WIDTH + ((x - dx) % WIDTH)
        negatives[f"shift_{dx}_{dy}"] = score(hits(outputs[0][pos], outputs[1][pos]), edge)
    active = [np.flatnonzero(s) for s in sources]
    seen = [np.zeros(idx.size, bool) for idx in active]
    home = [np.zeros(idx.size, bool) for idx in active]
    prior = [np.zeros(d.size, bool) for _ in sources]
    other = np.zeros(d.size, bool)
    best = {k: dict(pairs=0, max_D=0, max_E=0, score=0.0) for k in ("temporal", "bc", "other_csi")}
    gap = keys[1] - keys[0]
    for k, p in latches.items():
        frame = plane(p["sha256"])
        right = frame[d]
        for i, idx in enumerate(active):
            if p["us"] < pair[i]["wrapper_us"]:
                seen[i] |= frame[idx] == sources[i][idx]
                prior[i] |= right == targets[i]
            if k in bc:
                home[i] |= frame[idx] == sources[i][idx]
        previous = k - gap
        if previous in latches and [previous, k] != keys:
            matched = hits(plane(latches[previous]["sha256"])[d], right)
            other |= matched
            row = score(matched, edge)
            record_negative(best["temporal"], row, "latches", [previous, k])
            if previous in bc and k in bc:
                record_negative(best["bc"], row, "latches", [previous, k])
    # Reverse the test. Keep both A1 outputs and D/E fixed and substitute every
    # other change of distinct video bytes, including screens outside Audio.
    selected = [r["source"]["video_sha256"] for r in pair]
    same_transitions = 0
    for (i, a), (j, b) in zip(inputs, inputs[1:]):
        if a == b:
            continue
        if [a, b] == selected:
            same_transitions += 1
            continue
        matched = (raster(a)[d] == expected[0]) & (raster(b)[d] == expected[1])
        record_negative(best["other_csi"], score(matched, edge), "sequences", [i, j])
    negatives.update(best)
    novel, bc_exact = [], []
    for i, idx in enumerate(active):
        same = outputs[i][idx] == sources[i][idx]
        novel.append(int((same & ~seen[i]).sum()))
        bc_exact.append(int((same & home[i]).sum()))
    return dict(negative=negatives, novel_before_wrapper=novel, already_in_bc=bc_exact,
                unique_vs_temporal=int((actual & ~other).sum()), same_csi_transitions=same_transitions,
                novel_either_phase=int((actual & ~(prior[0] & prior[1])).sum()))


def compare(pair, latches, bc, planes, rasters, inputs, plane, raster):
    sources = [raster(r["source"]["video_sha256"]) for r in pair]
    outputs = [plane(r["a1"]["sha256"]) for r in pair]
    d = changes(*sources)
    edge = edges(sources, d)
    hits = (sources[0][d] == outputs[0][d]) & (sources[1][d] == outputs[1][d])
    result = controls(pair, sources, outputs, d, edge, latches, bc, plane, inputs, raster)
    control = pair[0]["control"]
    baseline = va.pixels_for(planes, control["sha256"])
    frames, static = [], []
    for r in pair:
        s, a = r["source"], r["a1"]
        src = va.pixels_for(rasters, s["video_sha256"])
        static.append([va.overlap(src, baseline, out.tobytes()) for out in outputs])
        frames.append(dict(seq=s["frame"], video_id=s["video_id"], capture=s["video_capture"],
                           screen=s["video_screen"], source_sha256=s["video_sha256"], source_crc32=s["video_crc32"],
                           input_file=rasters[s["video_sha256"]][0].name, a1_file=planes[a["sha256"]][0].name,
                           capture_us=r["capture_us"], dma_us=r["dma_us"], wrapper_us=r["wrapper_us"], a1=a))
    paired = score(hits, edge)
    worst = max(n["score"] for n in result["negative"].values())
    detail = geometry(d[hits & edge])
    covered = all(n.get("pairs", 1) > 0 for n in result["negative"].values())
    result.update(frames=frames, control=control, static_by_source_then_output=static,
                  controls_complete=covered, crossed_k28=static[0][1]["passed"] or static[1][0]["passed"],
                  D=dict(hits=paired["D"], total=d.size, **geometry(d[hits])),
                  E=dict(hits=paired["E"], total=int(edge.sum()), **detail),
                  score=paired["score"], margin=paired["score"] - worst,
                  k28_pixels_both=static[0][0]["passed"] and static[1][1]["passed"],
                  f5_local_thresholds=covered and paired["D"] >= 500 and detail["tiles_8"] >= 4
                  and paired["score"] >= 0.5 and paired["score"] - worst >= 0.1)
    return result


def analyze(root, requested=None):
    root = Path(root)
    if len(root.parts) == 1 and re.fullmatch(r"L\d{3,5}", root.name):
        root = RUNS / root
    report = dict(run=root.name, status="invalid", clock="CLOCK_MONOTONIC", requested=requested,
                  content_verified=False, issues=[])
    try:
        retention.check_run(root)
        before = snapshot(root)
        owners, latches, bc, planes, rasters, inputs = recording(root, report)
        if requested:
            report["requested_latches"] = [dict(latch=k, us=latches.get(k, {}).get("us"),
                                                  eligible=k in owners) for k in requested]

        @lru_cache(maxsize=4)
        def plane(digest):
            return np.frombuffer(va.pixels_for(planes, digest), dtype="<u4") & 0xffffff

        @lru_cache(maxsize=2)
        def raster(digest):
            return np.frombuffer(va.pixels_for(rasters, digest), dtype="<u4")

        ranked = []
        candidates = [requested] if requested else [(k, k + 1) for k in owners]
        for i, j in candidates:
            if i not in owners or j not in owners or i >= j:
                continue
            a, b = owners[i], owners[j]
            x, y = a["source"], b["source"]
            if (a["request_us"] != b["request_us"] or x["video_sha256"] == y["video_sha256"]
                    or x["video_capture"] >= y["video_capture"] or a["a1"]["us"] >= b["wrapper_us"]):
                continue
            s0, s1 = raster(x["video_sha256"]), raster(y["video_sha256"])
            d = changes(s0, s1)
            matches = (plane(a["a1"]["sha256"])[d] == s0[d]) & (plane(b["a1"]["sha256"])[d] == s1[d])
            ranked.append(dict(latches=[i, j], hits=int(matches.sum()), total=d.size))
        ranked.sort(key=lambda r: -r["hits"])
        report.update(pairs_tested=len(ranked), shortlist=ranked[:5], status="no_eligible_pair")
        if report["issues"]:
            # Local candidates cannot replace missing latches in the temporal controls.
            report["status"] = "invalid"
        elif ranked:
            pair = [owners[k] for k in ranked[0]["latches"]]
            result = compare(pair, latches, bc, planes, rasters, inputs, plane, raster)
            partial = result["controls_complete"] and result["margin"] >= 0.1
            report.update(result=result, status="partial" if partial else "inconclusive")
        va.check(snapshot(root) == before, "Recording changed during analysis")
    except (OSError, EOFError, va.ZlibError, ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
        report.pop("result", None)
        report.update(status="invalid")
        report["issues"].append(f"{type(exc).__name__}: {exc}")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--latches", type=int, nargs=2, metavar=("FIRST", "SECOND"))
    args = parser.parse_args()
    result = analyze(args.run, args.latches)
    print(json.dumps(result, indent=2, allow_nan=False))
    raise SystemExit(2 if result["status"] == "invalid" else int("result" not in result))
