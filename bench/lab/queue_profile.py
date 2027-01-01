"""Profile closed J285 timelines on the host monotonic clock (microseconds).

Windows are (start, end]. Rank gaps assume ordered delivery of the three
observed types. They do not measure queue depth or confirm a visible change.
MFL samples include neutral updates. Only speed is checked by value here.
APP supervision uses consecutive publications as boundaries. Missing intervals
and null queue details indicate insufficient evidence for a unique match.
APP FIFO counts stop at app.event, before handler completion. Pending includes
both the unfinished batch and messages not yet taken by a batch. Positive
margins mean time left at the actual read of the APP flag.
Independent ordinal inversions retain trace order at microsecond resolution.
Concurrent operations on the same channel cannot justify a FIFO rank.
"""
import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
from itertools import groupby
import json
from pathlib import Path
from typing import TYPE_CHECKING

if __package__:
    from . import retention
else:
    import retention


SIGNALS = ("speed", "design", "mfl")
GSS = tuple("gss." + k for k in SIGNALS)
IPC = tuple("ipc." + k for k in SIGNALS)
HMI = ("speed.raw", "design.received", "key.view.guard")
# Observed channel 0 layouts (J3, H19). The 35-byte coding block carries
# none of these signals. An MFL marker gives no evidence of a key code.
SPI_MARKERS = {
    10: (), 35: (), 72: (),
    40: ("gss.speed", "gss.mfl"),
    69: ("gss.design",), 76: ("gss.design",), 104: ("gss.design",),
    109: GSS, 116: GSS,
}
APP = ("app.batch", "app.depth", "app.lock", "app.locked")
# J285 alive.reply(3) writes the fourth flag. A scan can stop at an earlier slot.
APP_BYTE = 0x37E69A8
QUEUE_TRACE = ("app.enqueue", "app.batch", "app.event")
ALIVE = ("alive.publish", "alive.reply", "alive.check", "alive.store")
FIFO_TRACE = QUEUE_TRACE + ("app.target",)
# Observed SW0088 APP broadcast destinations, in enqueue order.
APP_FANOUT = (0, 1, 2, 3, 5, 6)
PROBE_CHANNEL = {"app.enqueue": "rdx", "app.batch": "rbx", "app.event": "r13",
                 "app.target": "rcx", "alive.reply": "rdi", "alive.check": "address",
                 "alive.store": "address"}
DELAY_IDS = (129, 142, 101)
INTERVAL_US = 10_000_000


def window(events, start, end):
    def inside(e):
        return start < e["us"] <= end

    def counts(names):
        values = {k: sum(map(inside, events[n])) for k, n in zip(SIGNALS, names)}
        return dict(values, total=sum(values.values()))

    ipc, hmi = counts(IPC), counts(HMI)
    app = {k: sum(map(inside, events[k])) if events[k] else None for k in APP}
    # Keep raw probe registers separate from a decoded depth measurement.
    for name, field in (("app.batch", "rdx"), ("app.depth", "r12"),
                        ("app.depth", "rax"), ("app.locked", "wait_us")):
        values = [e[field] for e in events[name] if inside(e) and field in e]
        if values:
            app[f"{name}.{field}"] = dict(count=len(values), min=min(values), max=max(values), last=values[-1])
    latches = sum(inside(e) for e in events["gpu.present"] if e.get("different"))
    return dict(duration_us=end - start, latches=latches, ipc=ipc, hmi=hmi, app=app,
                rank_gap_delta=ipc["total"] - hmi["total"])


def _spi_speeds(rows, events, start, pointer):
    """Return GSS speeds for complete packets in the continuous SPI prefix.

    Gaps end the prefix. Contradictory markers or timing reject the model.
    """
    # RTE publishes one extra design and MFL snapshot at startup.
    design, mfl = (next((e for e in events[k] if e["us"] >= start), None)
                   for k in ("gss.design", "gss.mfl"))
    if not design or not mfl or min(design["us"], mfl["us"]) <= start:
        return []
    markers = (e for e in rows if (e["name"] == "gss.speed" and e["rdx"] == pointer)
               or (e["name"] == "gss.design" and e is not design)
               or (e["name"] == "gss.mfl" and e is not mfl))
    dispatch, samples = events["spi.dispatch"], events["kss.instruments"]
    matched = []
    last_us = -1
    for i, packet in enumerate(dispatch[:512], 1):
        channel, size = packet.get("rdi"), packet.get("rsi")
        if (type(packet.get("n")) is not int or packet["n"] != i
                or type(channel) is not int or channel < 0
                or i > 1 and packet["us"] <= dispatch[i - 2]["us"]):
            break
        if channel != 0:
            continue
        if type(size) is not int or size not in SPI_MARKERS:
            break
        speed = None
        for name in SPI_MARKERS[size]:
            marker = next(markers, None)
            if marker is None:
                return matched
            if marker["name"] != name or marker["us"] <= max(last_us, packet["us"]):
                return []
            last_us = marker["us"]
            if name == "gss.speed":
                speed = marker
        if speed is None:
            continue
        n = len(matched)
        if n == len(samples):
            break
        # Require a unique ACK before the very next dispatch on any channel.
        # A sampled successor cannot close this window. GSS itself may lag.
        if i < len(dispatch) and dispatch[i].get("n") != i + 1:
            break
        end = dispatch[i]["us"] if i < len(dispatch) else float("inf")
        if not packet["us"] < samples[n]["us"] < end:
            return []
        if n + 1 < len(samples) and samples[n + 1]["us"] < end:
            break
        matched.append(speed)
    return matched


def alignment(rows, events, missing):
    """Validate the typed prefixes and bound the KSS -> GSS ordinal model (J3)."""
    def stream(names, since=0):
        return [(names.index(e["name"]), e["us"]) for e in rows
                if e["name"] in names and e["us"] >= since]

    def prefix(a, b, last_in=-1):
        # Equal timestamps alone cannot establish the order of two signals.
        last_out = -1
        for (x, t), (y, u) in zip(a, b):
            if x != y or t <= last_in or u <= last_out or t >= u:
                return False
            last_in, last_out = t, u
        return bool(b) and len(a) >= len(b)

    ipc = stream(IPC)
    checks = dict(ipc_hmi_prefix=prefix(ipc, stream(HMI)), gss_ipc_prefix=None,
                  matched_spi_samples=0, speed_values_match=None)
    if len(events["gss.rte_full"]) != 1 or missing:
        return checks, {}
    start = events["gss.rte_full"][0]["us"]
    checks["gss_ipc_prefix"] = prefix(stream(GSS, start), ipc, start)
    speed = events["gss.speed"]
    pointer, count = Counter(e.get("rdx") for e in speed).most_common(1)[0]
    if count * 2 <= len(speed):
        return checks, {}

    matched = _spi_speeds(rows, events, start, pointer)
    checks["matched_spi_samples"] = len(matched)
    if not checks["gss_ipc_prefix"] or not checks["ipc_hmi_prefix"]:
        return checks, {}
    offset = sum(e["us"] < start for e in speed)
    ranks = {n: e["n"] - offset for n, e in enumerate(matched, 1)}
    samples = events["kss.instruments"]
    reads, writes = events["speed.raw"], events["speed.set"]
    comparable = [(reads[rank - 1]["value"], samples[n - 1]["speed"] * 100)
                  for n, rank in ranks.items() if 1 <= rank <= len(reads)]
    if not comparable:
        return checks, {}
    checks["speed_values_match"] = (
        len(reads) == len(writes)
        and all(r["value"] == w["rsi"] and r["us"] < w["us"] for r, w in zip(reads, writes))
        and all(w["us"] < r["us"] for w, r in zip(writes, reads[1:]))
        and all(read == expected for read, expected in comparable))
    return checks, ranks if checks["speed_values_match"] else {}


def commands(events, ranks, origin):
    """Only speed has both a command value and a read in the typed prefix."""
    requests, samples = events["vehicle.request"], events["kss.instruments"]
    ipc, reads = events["ipc.speed"], events["speed.raw"]
    for i, req in enumerate(requests):
        seq, target = req["seq"], req["speed_kmh"]
        result = dict(seq=seq, speed_kmh=target, request_us=req["us"], rank_proxy=None,
                      hmi_us=None, request_to_hmi_us=None, issued_to_hmi_us=None)
        batch = [e for e in samples if e.get("command") == seq]
        acks = [e for e in events["vehicle.spi_ack"] if all(
            k in req and e.get(k) == req[k] for k in ("instance", "seq", "speed_kmh", "tach_rpm"))]
        if (not batch or len(acks) != 1 or sum(r["seq"] == seq for r in requests) != 1
                or not req["us"] <= batch[0]["us"] <= acks[0]["us"]
                or any((e.get("speed"), e.get("rpm")) != (target, req["tach_rpm"]) for e in batch)):
            yield dict(result, status="unverified_command")
            continue
        n = batch[0].get("n")
        result.update(kss_n=n, kss_us=batch[0]["us"], request_to_ack_us=acks[0]["us"] - req["us"])
        if origin is not None and "issued_us" in req:
            issued = req["issued_us"] - origin
            if 0 <= issued <= req["us"]:
                result.update(issued_us=issued, issued_to_ack_us=acks[0]["us"] - issued)
        rank = ranks.get(n)
        if rank is None or n < 2:
            yield dict(result, status="unverified_rank")
        elif samples[n-2]["speed"] == target:
            yield dict(result, status="unchanged_speed")
        elif rank <= 1:
            yield dict(result, status="initial_state")
        elif rank > len(ipc):
            yield dict(result, status="ipc_not_reached", gss_rank=rank)
        elif rank > len(reads):
            yield dict(result, status="hmi_not_reached", rank_proxy=rank,
                       ipc_proxy_us=ipc[rank-1]["us"], reads_short=rank - len(reads))
        else:
            change = reads[rank-1]["us"]
            if reads[rank-2]["value"] != samples[n-2]["speed"] * 100 or change < batch[0]["us"]:
                yield dict(result, status="change_mismatch")
                continue
            if "issued_us" in result:
                result["issued_to_hmi_us"] = change - result["issued_us"]
            yield dict(result, status="observed", rank_proxy=rank, ipc_proxy_us=ipc[rank-1]["us"],
                       hmi_us=change, request_to_hmi_us=change - req["us"],
                       kss_to_hmi_us=change - batch[0]["us"],
                       after_next_request=i + 1 < len(requests) and change >= requests[i+1]["us"])


def queue_waits(cycle, publish, reply, *, replayed=None):
    """Match the observed broadcast and queue, without assuming a FIFO rank."""
    enqueues = cycle["app.enqueue"]
    events = [e for e in cycle["app.event"] if e.get("r13") == 0]
    broadcasts = [e["us"] for e in events if e.get("rax") == 101]
    if len(broadcasts) != 1:
        return None
    event = broadcasts[0]
    # Other producers can enqueue first. Identify a unique q0 -> q1 pair
    # and require the complete fan-out, which can finish after the APP reply.
    candidates = [i for i, (a, b) in enumerate(zip(enqueues, enqueues[1:]))
                  if a["us"] <= event and a.get("rdx") == 0 and b.get("rdx") == 1
                  and a.get("rsi") and a["rsi"] == b.get("rsi")]
    if len(candidates) != 1:
        return None
    i = candidates[0]
    fanout = enqueues[i:i + len(APP_FANOUT)]
    enqueue, peer = fanout[:2]
    if (tuple(e.get("rdx") for e in fanout) != APP_FANOUT
            or any(not e.get("rdi") or e.get("rsi") != enqueue["rsi"] for e in fanout)
            or len({e["rdi"] for e in fanout}) != len(fanout)
            or any(a["us"] >= b["us"] for a, b in zip(fanout, fanout[1:]))):
        return None
    start = enqueue["us"]
    if any(e.get("rdx") == 0 and e.get("rsi") == enqueue["rsi"] and e["us"] <= event
           for e in enqueues if e is not enqueue):
        return None
    batches = [e for e in cycle["app.batch"]
               if e.get("rbx") == enqueue["rdi"] and start <= e["us"] <= event]
    if not batches or not publish < start < batches[-1]["us"] < event < reply:
        return None
    batch = batches[-1]["us"]
    # Another CPU can take q0 while the producer is still posting to q1.
    # Require the exact q0 enqueue and batch from the independent FIFO replay.
    if peer["us"] >= batch and (
            not batch < peer["us"] < event or None in (batches[-1].get("cpu"), peer.get("cpu"))
            or batches[-1]["cpu"] == peer["cpu"] or not replayed
            or replayed.get(event, {}).get("enqueue_us") != start or replayed[event]["batch_us"] != batch):
        return None
    # A previous batch may be reported while this message is fanning out.
    # Exclude it only if all its events were observed before the next batch.
    for previous, following in zip(batches, batches[1:]):
        count = sum(previous["us"] < e["us"] < following["us"] for e in events)
        if not count or count != previous.get("rdx"):
            return None
    if sum(batch < e["us"] <= event for e in events) > batches[-1].get("rdx", 0):
        return None
    return dict(queue_address=enqueue["rdi"], enqueue_us=start, batch_us=batch, event_us=event,
                publish_to_enqueue_us=start - publish, enqueue_to_batch_us=batch - start,
                batch_to_event_us=event - batch, event_to_reply_us=reply - event)


def supervision(rows, events, totals, end):
    """Keep local APP evidence separate from other slots and later failure reports."""
    probes = ALIVE + QUEUE_TRACE
    # Concurrent probes can be recorded in reverse ordinal order at the same us.
    missing = [k for k in probes if not events[k]
               or {e.get("n") for e in events[k]} != set(range(1, len(events[k]) + 1))
               or totals.get(k, {}).get("count", len(events[k])) != len(events[k])]
    queue_observed = not set(missing).intersection(QUEUE_TRACE)
    last = events["gpu.present"][-1]["us"]
    result = dict(app_byte_address=APP_BYTE, missing_or_sampled=missing,
                  alive_failed_us=[e["us"] for e in events["alive.failed"]],
                  last_present_us=last, last_present_to_end_us=end - last, cycles=[])
    starts = [i for i, e in enumerate(rows) if e["name"] == "alive.publish"]
    pending_reply = False
    for i, stop in zip(starts, starts[1:] + [len(rows)]):
        publication = rows[i]
        publish = publication["us"]
        cycle = defaultdict(list)
        for e in rows[i + 1:stop]:
            if e["name"] in probes:
                cycle[e["name"]].append(e)

        # A check belongs to the preceding publication. Never borrow a reply
        # or a flag read from the next cycle, even when probes are sampled.
        replies = [e for e in cycle["alive.reply"] if e.get("rdi") == 3]
        checks = [e for e in cycle["alive.check"] if e.get("address") == APP_BYTE]
        stores = [e for e in cycle["alive.store"] if e.get("address") == APP_BYTE]
        # Back-to-back publications can both be candidates for the same reply.
        ambiguous = pending_reply
        pending_reply = not replies and not checks and not stores
        record = dict(publish_n=publication.get("n"), publish_us=publish,
                      other_replies=[dict(slot=e["rdi"], us=e["us"]) for e in cycle["alive.reply"]
                                     if e.get("rdi") not in (None, 3)],
                      other_failed_checks=[dict(address=e["address"], us=e["us"])
                                           for e in cycle["alive.check"] if e.get("access") == "rd"
                                           and e.get("size") == 1 and e.get("value") == 0
                                           and e.get("address") not in (None, APP_BYTE)],
                      check_status="unmeasurable", reply_timing="unmeasurable", queue=None)
        result["cycles"].append(record)
        if publication.get("rsi") != 101 or "alive.publish" in missing or ambiguous:
            continue
        if (len(checks) == 1 and checks[0].get("access") == "rd" and checks[0].get("size") == 1
                and checks[0].get("value") in (0, 1) and checks[0]["us"] > publish):
            check = checks[0]
            record.update(check_us=check["us"], check_value=check["value"],
                          check_status="passed" if check["value"] else "failed",
                          publish_to_check_us=check["us"] - publish)
        if (len(stores) == 1 and stores[0].get("access") == "wr" and stores[0].get("size") == 1
                and stores[0].get("value") == 1 and stores[0]["us"] > publish):
            record["store_us"] = stores[0]["us"]
        if len(replies) != 1 or "alive.reply" in missing or replies[0]["us"] <= publish:
            continue
        reply = replies[0]["us"]
        record.update(reply_us=reply, publish_to_reply_us=reply - publish)
        if "check_us" in record and reply != record["check_us"]:
            delta = reply - record["check_us"]
            record.update(reply_minus_check_us=delta, reply_margin_us=-delta,
                          reply_timing="late" if delta > 0 else "before_check")
            store = record.get("store_us")
            if store is not None and reply < store and store != record["check_us"]:
                record["store_margin_us"] = record["check_us"] - store
        if queue_observed:
            record["queue"] = queue_waits(cycle, publish, reply)
    return result


def check_source(directory, rows, totals, origin, end):
    """Corroborate only the APP and supervision inputs against this launch."""
    def load(name):
        return json.loads((directory / f"{name}.json").read_bytes())

    args, options = load("experiment")["args"], load("run")["options"]
    marks = [(t, name) for t, name in load("host") if name in ("qemu.launch", "observation.end")]
    launches = [e["us"] for e in rows if e["name"] == "qemu.launch"]
    if len(launches) != 1:
        raise ValueError("Expected one QEMU launch")
    launch = launches[0]
    if (any(m["name"] != directory.name or m["app_trace"] != "True" for m in (args, options))
            or not origin or not origin + launch <= load("x86")["host_us"] <= origin
            or any(e["run"] != directory.name for e in rows if "run" in e)
            or len({e["instance"] for e in rows if "instance" in e}) > 1
            or marks != [(origin + launch, "qemu.launch"), (origin + end, "observation.end")]):
        raise ValueError("Inconsistent run or observation clock")

    probes = FIFO_TRACE + ALIVE
    sites = {str(i): s for i, s in enumerate(load("sites")) if s["label"] in probes}
    if len(sites) != len(probes) or {s["label"] for s in sites.values()} != set(probes):
        raise ValueError("Missing or duplicate APP site")
    samples, summaries, cpu_time = [], {}, {}
    with (directory / "lifecycle.trace").open() as stream:
        header = stream.readline().split()
        if len(header) != 3 or header[:2] != ["origin", str(origin)] or not 0 < int(header[2]) <= 512:
            raise ValueError("Invalid trace origin")
        for line in stream:
            kind, index, *values = line.split()
            if kind == "end":
                if values or int(index) < origin + end or stream.readline():
                    raise ValueError("Invalid trace end")
                break
            if kind == "origin":
                raise ValueError("Multiple trace origins")
            if index not in sites or kind == "boot":
                continue
            name, regs = sites[index]["label"], sites[index]["regs"]
            if kind == "sum":
                count, last, translations, mismatches = map(int, values)
                if name in summaries:
                    raise ValueError(f"Duplicate summary for {name}")
                summaries[name] = dict(count=count, last_us=last - origin,
                                       translations=translations, mismatches=mismatches)
                continue
            when, cpu, n = map(int, values[:3])
            if (not origin < when <= origin + end or not 0 <= cpu < 8
                    or when < cpu_time.get(cpu, origin)):
                raise ValueError(f"Invalid sample for {name}")
            cpu_time[cpu] = when
            sample = dict(us=when - origin, name=name, cpu=cpu, n=n)
            if kind == "pc" and regs != ["mem"]:
                sample.update((k, int(v, 16)) for k, v in zip(regs, values[3:], strict=True))
            elif kind in ("rd", "wr") and regs == ["mem"]:
                address, size, value, pa, device = values[3:]
                sample.update(access=kind, address=int(address, 16), size=int(size),
                              value=int(value, 16), pa=int(pa, 16), device=device)
            else:
                raise ValueError(f"Invalid probe type for {name}")
            samples.append(sample)
        else:
            raise ValueError("Unclosed lifecycle trace")
    # CPUs can flush out of timestamp order. Preserve the recorded order of ties.
    samples.sort(key=lambda e: e["us"])
    if (summaries != {k: totals[k] for k in probes}
            or samples != [e for e in rows if e["name"] in probes]):
        raise ValueError("APP timeline or totals differ from lifecycle trace")


def replay_fifo(rows, address):
    """Consume q0 by rank. Reuse of a pointer after dispatch is normal."""
    incoming, batches, dispatched = [], [], []
    pending = set()
    taken = 0
    consumer = None
    for e in rows:
        name, us = e["name"], e["us"]
        if name == "app.enqueue":
            if (e["rdx"] == 0) != (e["rdi"] == address):
                raise ValueError("Inconsistent queue address")
            if e["rdx"] != 0:
                continue
            # A tied dispatch on another CPU cannot prove the pointer was free.
            tied_reuse = (consumer and us == consumer["us"] and e["cpu"] != consumer["cpu"]
                          and e["rsi"] == incoming[len(dispatched) - 1]["rsi"])
            if (not e["rsi"] or e["rsi"] in pending or tied_reuse
                    or incoming and us <= incoming[-1]["us"]):
                raise ValueError("Ambiguous q0 enqueue order or live pointer")
            incoming.append(e)
            pending.add(e["rsi"])
        elif name == "app.batch" and e["rbx"] == address:
            size = e["rdx"]
            if (size <= 0 or taken != len(dispatched) or taken + size > len(incoming)
                    or incoming[taken + size - 1]["us"] >= us
                    or dispatched and dispatched[-1]["event_us"] >= us):
                raise ValueError(f"Inconsistent q0 batch {e['n']}")
            batches.append(dict(n=e["n"], us=us, first_rank=taken + 1, size=size,
                                events=0, last_event_us=None))
            taken += size
        elif name == "app.event" and e["r13"] == 0:
            i = len(dispatched)
            if (i >= taken or us <= batches[-1]["us"] or not e["rsp"]
                    or consumer and e["rsp"] != consumer["rsp"]
                    or i and us <= dispatched[-1]["event_us"]):
                raise ValueError(f"Unordered or unbatched q0 event {e['n']}")
            consumer = e
            batch, enqueue = batches[-1], incoming[i]
            pending.remove(enqueue["rsi"])
            batch["events"] += 1
            batch["last_event_us"] = us
            dispatched.append(dict(id=e["rax"], rank=i + 1, targets=0,
                                   enqueue_us=enqueue["us"], batch_us=batch["us"], event_us=us,
                                   batch_n=batch["n"], batch_size=batch["size"], position=batch["events"]))
        elif name == "app.target" and e["rcx"] == 0:
            # One event can invoke several targets on the same stack.
            if (not consumer or e["rsp"] != consumer["rsp"]
                    or us == consumer["us"] and e["cpu"] != consumer["cpu"]
                    or e["rsi"] != incoming[len(dispatched) - 1]["rsi"]
                    or batches[-1]["n"] != dispatched[-1]["batch_n"]):
                raise ValueError(f"Unmatched q0 target {e['n']}")
            dispatched[-1]["targets"] += 1
    if not dispatched or any(not d["targets"] and d["id"] != 101 for d in dispatched):
        raise ValueError("Missing q0 target evidence")
    return incoming, batches, dispatched


def delay_stats(dispatched):
    """Nearest-rank quantiles over events reached in the interval."""
    def summary(values):
        values.sort()
        n = len(values)
        return dict(p50=values[(n - 1) // 2], p95=values[(95 * n - 1) // 100], max=values[-1])

    delays = {}
    for code in DELAY_IDS:
        samples = [e for e in dispatched if e["id"] == code]
        stats = dict(count=len(samples))
        if samples:
            for start, stop in (("enqueue", "batch"), ("batch", "event"), ("enqueue", "event")):
                stats[f"{start}_to_{stop}_us"] = summary(
                    [e[stop + "_us"] - e[start + "_us"] for e in samples])
        delays[str(code)] = stats
    return delays


def fifo_summary(rows, address, cycles, end):
    incoming, batches, dispatched = replay_fifo(rows, address)
    arrivals = [e["us"] for e in incoming]
    starts = [b["us"] for b in batches]
    times = [d["event_us"] for d in dispatched]
    taken = [0] + [b["first_rank"] - 1 + b["size"] for b in batches]
    # Concurrent producers and the consumer can share a timestamp. Count both
    # sides at that instant instead of taking a peak between tied observations.
    peak = max(rank - bisect_right(times, us) for rank, us in enumerate(arrivals, 1))

    def snapshot(us):
        queued, started, seen = (bisect_right(series, us) for series in (arrivals, starts, times))
        return dict(enqueued=queued, batches=started, batched=taken[started], events=seen,
                    pending=queued - seen, unbatched=queued - taken[started],
                    in_batch=taken[started] - seen,
                    oldest_pending_age_us=us - arrivals[seen] if seen < queued else None)

    def interval(start, stop):
        a, b = snapshot(start), snapshot(stop)
        delta = {key: b[key] - a[key] for key in ("enqueued", "batches", "batched", "events")}
        sizes = [batch["size"] for batch in batches[a["batches"]:b["batches"]]]
        return dict(start_us=start, end_us=stop, duration_us=stop - start, **delta,
                    max_batch_size=max(sizes, default=None),
                    pending_delta=b["pending"] - a["pending"], pending=b["pending"],
                    in_batch=b["in_batch"], unbatched=b["unbatched"],
                    oldest_pending_age_us=b["oldest_pending_age_us"],
                    delays=delay_stats(dispatched[a["events"]:b["events"]]))

    # 101 can bypass app.target. Require the independently matched broadcast,
    # batch and APP reply from this publication, even for an overdue response.
    broadcasts = {d["event_us"]: d for d in dispatched if d["id"] == 101}
    measurements = []
    boundaries = []
    for index, cycle in enumerate(cycles):
        publish, check, queue = cycle["publish_us"], cycle.get("check_us"), cycle["queue"]
        if queue is None and cycle.get("reply_us") is not None:
            if not boundaries:
                boundaries = [i for i, row in enumerate(rows) if row["name"] == "alive.publish"]
                if len(boundaries) != len(cycles):
                    raise ValueError("Inconsistent supervision boundaries")
                boundaries.append(len(rows))
            start_index, stop_index = boundaries[index:index + 2]
            if rows[start_index]["us"] != publish:
                raise ValueError("Inconsistent supervision timestamp")
            probes = defaultdict(list)
            for row in rows[start_index + 1:stop_index]:
                if row["name"] in QUEUE_TRACE:
                    probes[row["name"]].append(row)
            queue = queue_waits(probes, publish, cycle["reply_us"], replayed=broadcasts)
        details = dict(at_publish=snapshot(publish))
        if check is not None:
            details.update(at_check=snapshot(check), publish_to_check=interval(publish, check))
        if queue:
            d = broadcasts.pop(queue["event_us"], None)
            if not d or any(queue[k] != d[k] for k in ("enqueue_us", "batch_us")):
                raise ValueError(f"Unmatched q0 broadcast for publication {cycle['publish_n']}")
            details.update(rank=d["rank"], batch_n=d["batch_n"], batch_size=d["batch_size"],
                           position=d["position"])
            if check is not None:
                details["events_until_101"] = max(0, d["rank"] - details["at_check"]["events"])
                if check != d["event_us"]:
                    details["event_margin_us"] = check - d["event_us"]
        measurements.append((cycle, queue, details))
    if broadcasts:
        raise ValueError("Unmatched q0 supervision event")
    for cycle, queue, details in measurements:
        cycle["queue"] = queue
        cycle["fifo"] = details
    return dict(status="observed_prefix", queue_address=address, **snapshot(end), peak_pending=peak,
                matched_targets=sum(d["targets"] for d in dispatched),
                events_with_target=sum(bool(d["targets"]) for d in dispatched),
                broadcasts_without_target=sum(not d["targets"] for d in dispatched),
                open_batch=batches[-1]["events"] < batches[-1]["size"],
                batch_history=batches, delays=delay_stats(dispatched),
                intervals=[interval(start, min(start + INTERVAL_US, end))
                           for start in range(0, end, INTERVAL_US)])


def independent_inversions(key, samples):
    """Keep the original order. Only independent channels may tie across CPUs."""
    channel = PROBE_CHANNEL.get(key)
    expected, inversions = 1, []
    for us, records in groupby(samples, key=lambda e: e["us"]):
        group = list(records)
        if len(group) == 1:
            if group[0].get("n") != expected:
                return None
            expected += 1
            continue
        # The plugin timestamps before allocating the per-site ordinal and
        # prints later. Neither print order nor ordinal resolves a CPU race.
        ordinals = [e.get("n") for e in group]
        cpus = [e.get("cpu") for e in group]
        required = list(range(expected, expected + len(group)))
        expected += len(group)
        if len(set(cpus)) == 1 and ordinals == required:
            continue
        channels = [e.get(channel) for e in group]
        if (len(set(cpus)) != len(group) or None in cpus or None in channels
                or channel == "address" and any(e.get("size") != 1 for e in group)
                or len(set(channels)) != len(group) or set(ordinals) != set(required)):
            return None
        if ordinals != required:
            inversions.append(dict(name=key, us=us, ordinals=ordinals, cpus=cpus,
                                   channel=channel, values=channels))
    return inversions


def fifo_sample_limit(directory, events):
    """Only the verified long observer records more than 65,536 APP samples per site."""
    if not any(len(events[key]) > 65_536 for key in FIFO_TRACE):
        return 65_536
    if TYPE_CHECKING or __package__:
        from . import analyze as checks
    else:
        import analyze as checks

    return 327_680 if checks.verified_observer(directory) == checks.LONG_ALIVE_PLUGIN else 65_536


def app_fifo(directory, rows, events, totals, origin, end, cycles):
    """Only reconstruct ranks for a dense trace with unambiguous q0 order."""
    probes = FIFO_TRACE + ALIVE
    missing, unordered, inversions = [], [], []
    try:
        limit = fifo_sample_limit(directory, events)
    except (OSError, ImportError, KeyError, TypeError, IndexError, ValueError) as error:
        return {"status": "inconsistent", "issue": str(error)}
    for key in probes:
        samples, total = events[key], totals.get(key, {})
        if (not samples or len(samples) > (limit if key in FIFO_TRACE else 65_536)
                or total.get("count") != len(samples)
                or total.get("last_us") != samples[-1]["us"] or total.get("mismatches") != 0
                or type(total.get("translations")) is not int or total["translations"] <= 0):
            missing.append(key)
            continue
        tied = independent_inversions(key, samples)
        if tied is None:
            unordered.append(key)
        else:
            inversions.extend(tied)
    if missing or unordered:
        return dict(status="unavailable", missing_or_sampled=missing, unordered=unordered)
    try:
        check_source(directory, rows, totals, origin, end)
        addresses = {e["rdi"] for e in events["app.enqueue"] if e["rdx"] == 0}
        if len(addresses) != 1 or not all(addresses):
            raise ValueError("Expected one nonzero q0 address")
        result = fifo_summary(rows, addresses.pop(), cycles, end)
        if inversions:
            result["independent_ordinal_inversions"] = inversions
        return result
    except (OSError, KeyError, TypeError, ValueError) as error:
        return dict(status="inconsistent", issue=str(error))


def analyze(directory: Path) -> dict:
    timeline = retention.timeline(directory)
    ends = [e["us"] for e in timeline if e["name"] == "observation.end"]
    if len(ends) != 1 or any(a["us"] > b["us"] for a, b in zip(timeline, timeline[1:])):
        raise ValueError("Expected one closed, ordered timeline")
    end = ends[0]
    rows = [e for e in timeline if e["us"] <= end]
    events = defaultdict(list)
    for e in rows:
        events[e["name"]].append(e)
    first = next((e["us"] for e in events["gpu.present"] if e.get("different")), None)
    if first is None:
        raise ValueError("No nonuniform GPU presentation")
    split = min(first + 60_000_000, end)
    path = directory / "totals.json"
    totals = json.loads(path.read_bytes()) if path.is_file() else {}
    probes = GSS + IPC + HMI + ("speed.set", "kss.instruments", "gss.rte_full")
    fields = {"gss.speed": "rdx", "speed.raw": "value", "speed.set": "rsi",
              "kss.instruments": "speed", "gpu.present": "different"}
    missing = [k for k in probes + APP + ("gpu.present", "spi.dispatch")
               if not events[k] or any(e.get("n") != i for i, e in enumerate(events[k], 1))
               or k in fields and any(e.get(fields[k]) is None for e in events[k])
               or totals.get(k, {}).get("count", len(events[k])) != len(events[k])]
    checks, ranks = alignment(rows, events, set(missing).intersection(probes))
    missing.extend(k for k in ("vehicle.request", "vehicle.spi_ack") if not events[k])
    if "app.lock" not in missing and "app.locked" not in missing:
        pending = {}
        for e in rows:
            if e["name"] not in ("app.lock", "app.locked") or "rbx" not in e or "rsp" not in e:
                continue
            key = e["rbx"], e["rsp"]
            if e["name"] == "app.lock":
                pending[key] = e["us"]
            elif key in pending:
                e["wait_us"] = e["us"] - pending.pop(key)
    trace = directory / "lifecycle.trace"
    origin = None
    if trace.is_file():
        with trace.open("rb") as stream:
            header = stream.readline(128).split()
            if len(header) >= 2 and header[0] == b"origin":
                origin = int(header[1])
    alive = supervision(rows, events, totals, end)
    fifo = app_fifo(directory, timeline, events, totals, origin, end, alive["cycles"])
    return dict(run=directory.name, first_latch_us=first, end_us=end, missing_or_sampled=missing,
                rank_basis="1-based speed ordinal assuming FIFO", queue_depth=None,
                first_60s=window(events, first, split), rest=window(events, split, end),
                checks=checks, commands=list(commands(events, ranks, origin)),
                app_supervision=alive, app_fifo=fifo)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    print(json.dumps(analyze(parser.parse_args().directory), indent=2))
