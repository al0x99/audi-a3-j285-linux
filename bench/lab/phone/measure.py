#!/usr/bin/env python3
"""Rate and delay of the streams of one run: measure.py phone-streams.csv [FROM TO], seconds from the first A1 picture.

Delays start at the vehicle sample that the picture shows and use one host clock.
"visible" reads the frame number back from the original A1 picture, up to its publication by the scan plugin.
"""
import argparse
from collections import defaultdict
import csv
import json
from pathlib import Path


def describe(values, seconds):
    values = sorted(values)
    if not values:
        return dict(count=0)
    pick = lambda q: round(values[min(len(values) - 1, int(q * len(values)))] / 1000, 1)
    return dict(count=len(values), per_second=round(len(values) / seconds, 2),
                median_ms=pick(.5), p95_ms=pick(.95), max_ms=pick(1))


def unique(rows, key):
    indexed = {}
    for row in rows:
        identity = key(row)
        if identity in indexed:
            raise ValueError(f"Ambiguous sample identity {identity}")
        indexed[identity] = row
    return indexed


def browser(by, seconds, proof, movie_log):
    """Use the host's receipt of the browser's next animation callback, not a display scanout."""
    result = {}
    for kind in ("desk0", "desk2", "desk3"):
        receipts = by(kind)
        # Older logs contain desk2 from all pages without monotonic dispatch/receipt times.
        timed = [r for r in receipts if 0 < r["b_us"] <= r["c"]]
        gaps = [b["c"] - a["c"] for a, b in zip(timed, timed[1:])]
        result[kind] = dict(sample_to_ack=describe((r["a_us"] - r["sample_us"] for r in timed), seconds),
                            send_to_ack=describe((r["c"] - r["b_us"] for r in timed), seconds),
                            max_gap_ms=max(gaps) / 1000 if gaps else None,
                            gaps_over_100ms=sum(gap > 100_000 for gap in gaps), untimed=len(receipts) - len(timed))
    if not proof:
        return result
    samples = [s for s in proof["samples"] if s["verified"]]
    def receipts(kind):
        return unique((r for r in by(kind) if 0 < r["b_us"] <= r["c"]),
                      lambda r: (r["seq"], r["sample_us"]))

    pages, central = receipts("desk3"), receipts("desk0")
    publications = unique(by("a1"), lambda r: r["c"])
    offers = unique(by("offer"), lambda r: (r["seq"], r["a_us"]))
    movies = unique(by("movie"), lambda r: r["seq"])
    movie_samples = {}
    if movies:
        with movie_log.open() as stream:
            movie_samples = unique(csv.DictReader(stream), lambda r: int(r["number"]))
        for number, row in movies.items():
            src = movie_samples[number]
            if int(src["jpeg_bytes"]) != row["bytes"] or row["b_us"] not in (0, int(src["sample_us"])):
                raise ValueError(f"Movie sample mismatch at {number}")
    reached = defaultdict(list)
    both = defaultdict(list)
    skew = defaultdict(list)
    totals = defaultdict(int)
    for s in samples:
        v = s["a1"]
        frame, kind = v["publication_frame"], s["kind"]
        publication = publications.get(frame)
        epoch = publication["a_us"] if publication else None
        totals[kind] += 1
        ack = pages.get((frame, epoch))
        if not ack:
            continue
        # viewer.Frames carries the metadata time. The recorder can finish copying much later.
        stamp = proof["origin_us"] + v["metadata_us"]
        if (stamp > ack["b_us"] or s["source_host_us"] > stamp
                or abs(ack["c"] - stamp - (ack["a_us"] - epoch)) > 2_000):
            raise ValueError(f"Inconsistent A1 timestamp at frame {frame}")
        reached[kind].append(ack["c"] - s["source_host_us"])
        # Film and vehicle numbers can coincide. Match source time first, then the entire receipt key.
        number = s["number"]
        if kind == "video":
            source = movies.get(number)
            if source and int(movie_samples[number]["sample_us"]) != s["source_host_us"]:
                raise ValueError(f"Unexpected movie clock at {number}")
        else:
            source = offers.get((number, s["source_host_us"]))
        other = central.get((number, source["sample_us"])) if source else None
        if other:
            both[kind].append(ack["a_us"] - other["sample_us"])
            skew[kind].append(abs(ack["c"] - other["c"]))
    result["verified_only"] = {
        kind: dict(verified_candidates=n, source_offer_to_a1_ack=describe(reached[kind], seconds),
                   simultaneous_source_to_a1_ack=describe(both[kind], seconds),
                   absolute_display_skew=describe(skew[kind], seconds))
        for kind, n in totals.items()}
    return result


def measure(path, begin=0.0, end=1e9, proof=None):
    with open(path) as stream:
        rows = [{k: v if k == "kind" else int(v) for k, v in row.items()} for row in csv.DictReader(stream)]
    a1 = [r for r in rows if r["kind"] == "a1"]
    if not rows:
        raise ValueError("No streaming samples")
    origin = a1[0]["a_us"] if a1 else rows[0]["sample_us"]
    def stamp(row):
        if row["kind"] in ("central", "cluster", "ultra"):
            return row["c"]
        if row["kind"] == "raster":
            return row["b_us"]
        return row["sample_us"] if row["kind"] == "offer" else row["a_us"]
    rows = [r for r in rows if begin <= (stamp(r) - origin) / 1e6 <= end]
    if len(rows) < 2 or max(map(stamp, rows)) == min(map(stamp, rows)):
        raise ValueError("The chosen interval contains too few samples")
    seconds = (max(map(stamp, rows)) - min(map(stamp, rows))) / 1e6
    by = lambda kind: [r for r in rows if r["kind"] == kind]
    result = dict(seconds=round(seconds, 1))
    for kind in ("central", "cluster", "ultra", "raster"):
        result[kind] = describe([stamp(r) - r["sample_us"] for r in by(kind)], seconds)
    result["draw_ms"] = {k: describe([r["b_us"] - r["a_us"] for r in by(k)], seconds).get("median_ms")
                         for k in ("central", "cluster", "ultra")}
    result["ultra_on_page"] = describe([r["a_us"] - r["sample_us"] for r in by("desk2")], seconds)
    a1, first = by("a1"), {}
    for row in a1:
        if row["seq"] >= 0:
            first.setdefault(row["seq"], row["a_us"] - row["sample_us"])
    result["a1"] = dict(count=len(a1), per_second=round(len(a1) / seconds, 2),
                        with_phone_picture=sum(r["seq"] >= 0 for r in a1))
    result["visible"] = describe(first.values(), seconds)
    pairs = {r["seq"]: stamp(r) for r in by("central")}
    result["central_minus_cluster"] = describe([abs(pairs[r["seq"]] - stamp(r)) for r in by("cluster") if r["seq"] in pairs], seconds)
    evidence = None
    if proof:
        evidence = json.loads(proof.read_bytes())
        if (evidence["run"] != path.resolve().parent.parent.name or evidence.get("status") != "verified"
                or not evidence["passed"] or begin or end != 1e9):
            raise ValueError("A verified report for this entire paired run is required")
    result["browser"] = browser(by, seconds, evidence, path.with_name("movie-samples.csv"))
    return result


def main(path, begin=0.0, end=1e9, proof=None):
    print(json.dumps(measure(path, begin, end, proof), indent=1))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("begin", nargs="?", type=float, default=0.0)
    parser.add_argument("end", nargs="?", type=float, default=1e9)
    parser.add_argument("--proof", type=Path, help="Paired projection_proof.py report.json")
    main(**vars(parser.parse_args()))
