#!/usr/bin/env python3
"""Replay Audio and BC handshakes from closed phone runs, without starting a guest.

python3 -B lab/phone/contexts.py /path/to/L8508 /path/to/L8509

Event times are host CLOCK_MONOTONIC microseconds. The serial captures have no
timestamps. A sample dates the observation of a status, never its transmission.
Even a confirmed ID2/ID3 pair says nothing about pixels, DMA or the browser.
"""
import argparse
from collections import Counter
import json
from pathlib import Path
import sys

if __package__ and "." in __package__:
    from .. import sync
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import sync


AUDIO, BC = 0x20, 0xB0
HOME_14 = bytes.fromhex("03 b1 01 14 00 00 0e 00")
HOME_24 = bytes.fromhex("03 b1 01 24 00 00 0e 08")


def new_request(event):
    return event["name"] == "context.requested" and event["kind"] == 1


def exchange(events, start, stop, streams, acks, observations):
    request = events[start]
    target, tid = request["context"], request["tid"]
    expected_focus = 8 if target == AUDIO else 1
    window = [e for e in events[start:] if e["us"] < stop]
    same = [e for e in window if (e.get("context"), e.get("tid")) == (target, tid)]
    acceptance = next((e["us"] for e in same if e["name"] == "context.acknowledged"), None)
    grant = next((e["us"] for e in same if e["name"] == "context.granted"), None)
    states = [e for e in window if e["name"] == "cluster.state"]
    previous = next((e for e in reversed(events[:start]) if e["name"] == "cluster.state"), None)
    result = dict(context=f"{target:02X}", tid=f"{tid:02X}", request_us=request["us"],
                  retry_us=[e["us"] for e in same if e.get("kind") == 9],
                  previous_changed_id2=[previous["us"], previous["data"]] if previous else None,
                  accepted_us=acceptance, grant_event_us=grant,
                  stop_us=stop, outcome="no_acceptance_event")
    if acceptance is None:
        return result
    result["outcome"] = "uncorroborated"
    result["ack_delay_us"] = acceptance - request["us"]
    result["changed_id2"] = [[e["us"], e["data"]] for e in states if e["us"] >= acceptance]
    result["id0_after_ack"] = [[e["us"], e["data"]] for e in window
                               if e["name"] == "cluster.message" and e["us"] >= acceptance]
    # A retry can generate another ID0. Bind the first response to the logged
    # acceptance, and never recycle packets from a previous use of the TID.
    cluster, head = streams["J285"], streams["P3853"]
    focus = 8 if target == AUDIO else 0
    offer = bytes((1, target, focus, 0, 0, 0, 0, tid))
    answer = bytes((4, target, focus, 0, 0, 0, 0, tid))
    requests = [m for n, m in head.transactions if n == 1 and m.value == offer]
    replies = [m for n, m in cluster.transactions if n == 0 and m.value == answer]
    observed = [e for e in window if e["name"] == "cluster.message"
                and bytes.fromhex(e["data"]) == answer]
    if (len(requests) != 1 or not replies or len(observed) != len(replies)
            or observed[0]["us"] > acceptance or not requests[0].admitted or not replies[0].admitted
            or not requests[0].covered(acks["P3853"]) or not replies[0].covered(acks["J285"])):
        result["outcome"] = "unverified_exchange"
        return result
    result["id0_ack_us"] = [e["us"] for e in observed]
    # Index by raw packet. A repeated sample or a replay cannot advance a streak.
    advertised, matches = set(), {}
    current, longest = {}, {}
    first_home24 = None
    for now, eligible, pair, j, h in observations:
        if not acceptance <= now < stop:
            continue
        if (not h or h.first <= requests[0].last or not h.admitted or not h.sync
                or h.value[:2] != bytes((3, target)) or h.value[2] & 15 != expected_focus
                or not h.covered(acks["P3853"])):
            current = {}
            continue
        advertised.add(h.first)
        if (not eligible or not j or j.first <= replies[0].last or not j.admitted or not j.sync
                or not j.covered(acks["J285"])):
            current = {}
            continue
        if target == AUDIO and not matches and j.value == HOME_14:
            current.setdefault(j.first, now)
            if len(current) > len(longest):
                longest = current
        else:
            current = {}
        if pair == target:
            matches.setdefault(j.first, now)
            if j.value == HOME_24 and first_home24 is None:
                first_home24 = now
    samples = list(longest.values())
    result.update(id3_distinct=len(advertised), paired_id2_distinct=len(matches),
                  first_pair_sample_us=next(iter(matches.values()), None),
                  home24_pair_sample_us=first_home24, home14_before_pair=len(samples),
                  home14_first_two_sample_us=samples[:2], home14_last_sample_us=samples[-1] if samples else None,
                  home14_at_least_8s_sample_us=next((t for t in samples if t - samples[0] >= 8_000_000), None),
                  home14_sample_span_us=samples[-1] - samples[0] if samples else None)
    if grant is not None and grant >= acceptance and any(t >= grant for t in matches.values()):
        result["outcome"] = "paired"
        result["ack_to_grant_us"] = grant - acceptance
    elif target == AUDIO and len(samples) >= 2 and not matches and grant is None:
        result["outcome"] = "repeated_home14"
    return result


def analyze(directory):
    end = sync.observation_end(directory)
    if not end:
        raise ValueError(f"{directory}: missing or invalid observation.end")
    events = json.loads((directory / "kombi.json").read_bytes())
    if (not all(sync.unsigned(e["us"]) for e in events)
            or any(b["us"] < a["us"] for a, b in zip(events, events[1:]))):
        raise ValueError(f"{directory}: invalid event clock")
    streams = {s: sync.Stream(directory / name, n) for s, (name, n) in sync.SIDES.items()}
    acks = {s: streams[s].peer_acks(streams[peer]) for s, peer in
            (("J285", "P3853"), ("P3853", "J285"))}
    path = directory / "fpk-samples.jsonl"
    rows, status = sync.read_rows(path, samples=True)
    if status != "ok":
        raise ValueError(f"{path}: {status}")
    report, verified = sync.sample_report(path, streams, acks)
    observations = []
    for row, (now, eligible, pair) in zip(rows, verified, strict=True):
        if now != row["host_us"]:
            raise ValueError(f"{path}: sample history changed")
        j, h = (streams[s].sample_status(row[s])[1] for s in ("J285", "P3853"))
        observations.append((now, eligible, pair, j, h))
    attempts = []
    for i, e in enumerate(events):
        if not new_request(e) or e["context"] not in (AUDIO, BC) or e["us"] >= end:
            continue
        stop = next((f["us"] for f in events[i + 1:] if new_request(f) or f["name"] in
                     ("uart.closed", "link.restarted", "context.deferred", "context.declined",
                      "context.refused")), end)
        attempts.append(exchange(events, i, min(stop, end), streams, acks, observations))
    host = json.loads((directory / "host.json").read_bytes())
    return dict(run=directory.name, observation_end_us=end, reset_marks=[[t, name] for t, name in host
                if name.startswith("reset.")], discontinuities_us=report["discontinuities_us"],
                wire={s: dict(errors=dict(v.errors), restarts=v.restarts, ack_index=acks[s] is not None)
                      for s, v in streams.items()}, attempts=attempts)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runs", type=Path, nargs="+")
    args = parser.parse_args()
    runs = [analyze(path) for path in args.runs]
    counts = Counter(a["outcome"] for run in runs for a in run["attempts"] if a["context"] == "20")
    print(json.dumps(dict(clock="host CLOCK_MONOTONIC us", scope="UART only", audio=counts, runs=runs),
                     indent=2))
