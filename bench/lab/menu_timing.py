"""Time BrowserFpk menu selections in a closed Linux recording.

    python3 -B -m lab.menu_timing L083

Times are host CLOCK_MONOTONIC microseconds. The run origin and insert times
are absolute. Delays in each selection are relative to its insert unless
named otherwise. Negative margins exceed a host-side time budget. These
are observations, not the Java timer, causal effects or content recognition.
Only the separate sync verdicts can credit a request or a context change.
BC returns use guest milliseconds for cumulative animation steps. A zero
margin is the last admissible integer on either side of a fade window.
The second UART exchange reports byte 2, independently of DisplayStatus.
"""
import argparse
from collections import Counter
import json
from pathlib import Path
import re
import struct

if __package__:
    from . import fade, retention, sync
else:
    import fade, retention, sync


RUNS = Path(__file__).resolve().parents[1] / ".local-mmi/linux/runs"


def snapshot(root):
    return {path: retention.stamp(info) for path, info in retention.snapshot(root).items()}


def click_trace(root, browser, samples, inserts):
    """The browser can log the click after RUDI. Bound the join by consecutive actions."""
    rows, status = sync.read_rows(root / "browser.jsonl")
    if status != "ok" or any(not browser["started_us"] <= r["host_us"] <= browser["stopped_us"]
                             for r in rows):
        raise ValueError("Invalid browser event log")
    tagged = {}
    scenario, status = sync.read_rows(root / "menus.jsonl")
    if status not in ("ok", "missing", "empty"):
        raise ValueError(f"Invalid menu scenario: {status}")
    if scenario and scenario[0].get("parameters", {}).get("align_beat") is True:
        start = scenario[0]
        if (start["event"] != "start" or start["instance"] != browser["instance"]
                or start["parameters"]["run"] != browser["run"]):
            raise ValueError("Mixed aligned scenario")
        for event in scenario:
            if event["event"] == "requested":
                action = event["record"]
                when = action["host_us"]
                if (action["instance"] != browser["instance"] or when in tagged
                        or not start["host_us"] <= when <= event["host_us"]):
                    raise ValueError("Invalid aligned action")
                tagged[when] = (action["menu"], "menus.jsonl")
    for path in sorted(root.glob("beat-menu-*.jsonl")):
        records = [json.loads(line) for line in path.read_bytes().splitlines()]
        if not any(r.get("event") == "requested" for r in records):
            continue
        armed, issued = records
        action, sample = issued["action"], issued["fpk"]
        when = action["host_us"]
        if (armed["event"] != "armed" or issued["event"] != "requested" or when in tagged
                or action["instance"] != browser["instance"] or action["menu"] != armed["menu"]
                or not browser["started_us"] <= armed["host_us"] < sample["host_us"] <= when
                or sample != samples.get(sample["host_us"]) or not sample["ready"]
                or sample["J285"]["beats"] <= armed["fpk"]["J285"]["beats"]):
            raise ValueError(f"Inconsistent heartbeat action in {path.name}")
        tagged[when] = (action["menu"], path.name)
    clicks = []
    for line, row in enumerate(rows, 1):
        if row.get("event") != "click":
            continue
        when, menu = row["requested_us"], row["menu"]
        if (not browser["started_us"] <= when <= row["host_us"]
                or (clicks and when <= clicks[-1]["host_us"])):
            raise ValueError("Overlapping or stale browser actions")
        label, tag = tagged.pop(when, (menu, None))
        if label != menu:
            raise ValueError("Heartbeat action and click disagree")
        clicks.append(dict(line=line, menu=menu, requested_us=when, host_us=row["host_us"], marker=tag))
    by_insert = {}
    for i, click in enumerate(clicks):
        stop = clicks[i+1]["requested_us"] if i+1 < len(clicks) else browser["stopped_us"]
        window = [r for r in inserts if click["requested_us"] <= r["host_us"] < stop]
        if len(window) == 1 and fade.TARGET.get(window[0]["context"], (None,))[0] == click["menu"]:
            by_insert[window[0]["host_us"]] = click
            click["insert_us"] = window[0]["host_us"]
    return by_insert, [c for c in clicks if "insert_us" not in c], sorted(name for _, name in tagged.values())


def suffix_acks(streams, timing):
    """Index explicit ACK candidates after one incomplete P3853 prefix.

    Never alter the streams or use these candidates for verdicts. Reject a
    second reset, ambiguous sequence wrap or ACK preceding its packet.
    """
    mmi, cluster = streams.values()
    if (mmi.errors != Counter(partial_start=1, sequence_gap=1, missing_rstp_init=1)
            or cluster.errors or mmi.init_replies != 1 or len(cluster.inits) != 1):
        return None
    result = {}
    for side, stream, peer in (("P3853", mmi, cluster), ("J285", cluster, mmi)):
        if stream.restarts or [(e["kind"], e["sqn"]) for e in stream.handshake] != [("init", 0), ("ack", 1)]:
            return None
        start = next((i for i, p in enumerate(stream.packets) if p.offset == stream.handshake[0]["offset"]), None)
        if start is None or any(p.sqn != i % 256 for i, p in enumerate(stream.packets[start:])):
            return None
        offsets = {}
        number = -1
        for offset, sqn in peer.acks:
            number = sqn if number < 0 else number + ((sqn - number) & 255)
            offsets.setdefault(start + number, offset)
        if not offsets or not number < len(stream.packets) - start <= number + 256:
            return None
        for index, offset in offsets.items():
            p = stream.packets[index]
            if sync.byte_span(timing[peer.file], offset, offset + 1)[0] <= sync.byte_span(
                    timing[stream.file], p.offset, p.end)[1]:
                return None
        result[side] = offsets
    return result


def serial(root, origin):
    streams = {s: sync.Stream(root / f, i) for s, (f, i) in sync.SIDES.items()}
    timing = {}
    bridge = sync.bridge_report(root, streams, timeline=timing)
    if bridge["status"] != "ok" or not timing:
        raise ValueError("Missing or inconsistent UART timing")
    acks = {s: v.peer_acks(streams["J285" if s == "P3853" else "P3853"]) for s, v in streams.items()}
    events = sync.menu_events(streams, acks, timing)
    suffix = suffix_acks(streams, timing)
    if suffix:
        for event, candidate in zip(events, sync.menu_events(streams, suffix, timing), strict=True):
            event["suffix_ack_candidate"] = candidate["peer_acked"]
    beats, controls = {}, {}
    for side, stream in streams.items():
        beats[side] = []
        for msg in stream.heartbeats:
            if msg.admitted:
                first, stamp, line = sync.message_span(stream, msg, timing)
                beats[side].append((first-origin, stamp-origin, line))
        controls[side] = []
        for event, end in stream.control_spans:
            _, stamp, line = sync.byte_span(timing[stream.file], event["offset"], end)
            controls[side].append(dict(kind=event["kind"], line=line, from_origin_us=stamp-origin,
                                       sqn=event.get("sqn"), cleared_ack=event["cleared_ack"]))
    prefix = Counter()
    mmi = streams["P3853"]
    if "partial_start" in mmi.errors and mmi.handshake:
        for raw in (root / mmi.file).read_bytes()[:mmi.handshake[0]["offset"]].split(b"\x7e"):
            packet = sync.unframe(raw)
            if packet and packet[0] == 0x10 and packet[2] == 1:
                prefix[packet[3]] += 1
    return events, beats, controls, suffix is not None, dict(prefix)


def phase(start, beats, displays, controls):
    """Use a distinct preceding heartbeat, never a repeated counter or a future sample."""
    result = {}
    for side, pulses in beats.items():
        reset = max((e["line"] for e in controls[side] if e["kind"] in ("rstp_init", "init")
                     and e["from_origin_us"] < start), default=0)
        prior = next((p for p in reversed(pulses) if p[1] < start and p[2] > reset), None)
        before = displays[side]["before"]
        result[side] = dict(heartbeat_line=prior[2] if prior else None,
                            heartbeat_age_us=start-prior[1] if prior else None,
                            heartbeat_fresh=start-prior[0] < sync.BEAT_US if prior else None,
                            display_age_us=start-before["us"] if before and before["line"] > reset else None,
                            display_fresh=start-before["first_us"] < sync.STATUS_US
                            if before and before["line"] > reset else None)
    return result


def exchange(events, start, stop, target, response):
    """Keep all retries and duplicate replies for the first unambiguous command TID."""
    def key(e):
        return e["side"], e["id"], e["subtype"]

    window = [e for e in events if e["host_us"] >= start and e["first_us"] < stop]
    if not window:
        return dict(status="no_uart")
    tx = window[0]
    if (key(tx) != ("P3853", 1, 1) or tx["context"] != target
            or tx["first_us"] <= start or tx["host_us"] >= stop):
        return dict(status="unattributed", line=tx["line"])
    chain = [tx]
    for e in window[1:]:
        if e["tid"] != tx["tid"] or e["host_us"] >= stop:
            break
        retry = key(e) == ("P3853", 1, 9) and e["value"][2:] == tx["value"][2:]
        reply = key(e) == ("J285", 0, 4) and e["context"] in (target, fade.TARGET[target][2])
        if not (retry or reply):
            break
        if e["first_us"] <= chain[-1]["host_us"]:
            return dict(status="indeterminate_order", line=e["line"])
        chain.append(e)
    retries = [e for e in chain if e["subtype"] == 9]
    replies = [e for e in chain if e["subtype"] == 4]
    raw = [dict(line=e["line"], subtype=e["subtype"], context=e["context"], delay_us=e["host_us"]-start,
                peer_acked=e["peer_acked"], suffix_ack_candidate=e.get("suffix_ack_candidate"),
                admitted=e["admitted"]) for e in chain]
    out = dict(status="reply_observed" if replies else "tx_only", tid_hex=f'{tx["tid"]:02x}',
               packets=raw, retries=len(retries), replies=len(replies))
    if replies:
        first = replies[0]
        delay = first["host_us"] - tx["host_us"]
        out.update(tx_to_reply_us=delay, attempt_margin_us=sync.ATTEMPT_US-delay,
                   retries_after_first_reply=sum(e["first_us"] > first["host_us"] for e in retries))
        if response is not None:
            out.update(rudi_minus_first_reply_us=response-first["host_us"],
                       replies_before_200=sum(e["host_us"] < response for e in replies),
                       response_order="before_reply" if response < first["first_us"] else
                       "after_reply" if response > first["host_us"] else "indeterminate")
    return out


def responses(rows, request, stop):
    """Expose even unmatched replies without attaching them to a different session."""
    start, retrieve = request["host_us"], request["retrieve"]
    seen = [dict(line=i, delay_us=r["host_us"]-start, request=r.get("requestId"),
                 session=r.get("sessionId"), status=r.get("statusCode"), context=r.get("context"))
            for i, r in enumerate(rows, 1)
            if start < r["host_us"] < stop and r.get("connection") == request["connection"]
            and r.get("direction") == "P3853" and r.get("path") == "/kombidisplayresponses"
            and r.get("type") == "actionResponse"]
    context = request["context"]
    if (len(seen) == 1 and retrieve["status"] == "active" and request.get("status_code") == 200
            and sync.unsigned(request.get("response_request_id"))
            and request.get("response_request_id") == retrieve["requestId"]
            and request.get("response_context") in (context, fade.TARGET[context][2])
            and request["response_us"] == start + seen[0]["delay_us"]):
        return seen, request["response_us"]
    return seen, None


def display_trace(selection):
    start = selection["start_us"]
    expected = selection["expected"]
    changes = {}
    for key, side in (("sync.display", "P3853"), ("cluster.context", "J285")):
        rows = selection["probes"][key]
        changes[key] = None if rows is None else [
            row["us"] - start for row in rows if row["value"] == expected[side]]
    states = {}
    for side, display in selection["displays"].items():
        previous, target = display["before"], display["first_target"]
        states[side] = dict(before={k: previous[k] for k in ("context", "focus", "sync", "line")}
                            if previous else None, first_target_us=target["us"]-start if target else None,
                            first_target_line=target["line"] if target else None,
                            max_gap_after_target_us=display["max_gap_after_target_us"],
                            stable_to_end=display["stable_to_end"])
    picture = selection["a1"] or {}
    first = picture.get("first")
    latch = None
    if first:
        latch = dict(latch=first["latch"], delay_us=first["us"]-start,
                     published_delay_us=first["published_us"]-start, sha256=first["sha256"],
                     comparison=picture["comparison"])
    pair = selection["first_pair_us"]
    return dict(stage=selection["stage"], initial_context=selection["context_before"],
                last_context=selection["context_last"], writes_us=changes, statuses=states,
                first_pair_us=pair-start if pair is not None else None, stable_pair=selection["stable_pair"],
                first_a1=latch)


def app22_trace(root, origin):
    """Keep local observations only. Cross-CPU ordinal inversions do not define a FIFO."""
    if any(str(fade.load(root, name)[key].get("app_trace")) != "True"
           for name, key in (("experiment", "args"), ("run", "options"))):
        return None
    stamp, rows, totals = fade.k28.decode(root / "lifecycle.trace", fade.load(root, "sites"))
    if stamp != origin:
        raise ValueError("APP and menu clocks disagree")
    total = totals.get("app.event")
    events = [r for r in rows if r["name"] == "app.event"]
    # decode checks ordinal uniqueness and range, so counts establish coverage.
    if (not total or not events or not total["translations"] or total["mismatches"] or total["count"] != len(events)
            or any(r.get("r13") is None or r.get("rax") is None for r in events)):
        return None
    return [dict(us=r["us"], queue=r["r13"], n=r["n"]) for r in events if r["rax"] == 0x22]


def bc_confirmation(events, start, stop, display, focus):
    """The cluster initiates a separate transaction. Never borrow a reply by TID alone."""
    window = [e for e in events if e["host_us"] >= start and e["first_us"] < stop]
    commands = [e for e in window if (e["side"], e["id"], e["subtype"]) == ("P3853", 1, 1)]
    follow = [e for e in window if e["context"] == 0]
    if not follow:
        return dict(status="not_observed")
    if (len(commands) != 1 or commands[0] is not window[0] or commands[0]["context"] != 176 or len(follow) > 2
            or any(e["first_us"] <= start or e["host_us"] >= stop for e in window)):
        return dict(status="ambiguous_window")
    tx = follow[0]
    if (tx["side"] != "J285" or tx["id"] != 0 or tx["subtype"] != 1
            or not re.fullmatch(r"0100(?:00|01)20000000[0-9a-f]{2}", tx["value"])
            or len(display) != 1 or commands[0]["host_us"] >= display[0]
            or len([t for t in focus if display[0] < t < tx["first_us"]]) != 1):
        return dict(status="unattributed")

    def packet(e):
        return dict(delay_us=e["host_us"]-start, line=e["line"], tid_hex=e["value"][-2:],
                    byte2=int(e["value"][4:6], 16), admitted=e["admitted"], peer_acked=e["peer_acked"])

    result = dict(status="request_only", J285=packet(tx))
    if len(follow) == 2:
        reply = follow[1]
        if (reply["side"] != "P3853" or reply["id"] != 1 or reply["subtype"] != 4
                or not re.fullmatch(r"0400(?:00|01)00000000[0-9a-f]{2}", reply["value"])
                or reply["tid"] != tx["tid"] or reply["first_us"] <= tx["host_us"]
                or window.index(reply) != window.index(tx)+1):
            result["status"] = "unmatched_reply"
        else:
            result["P3853"] = packet(reply)
            result["status"] = "same_byte" if reply["value"][4:6] == tx["value"][4:6] else "different_byte"
    return result


def bc_return(selection, app22, events, start, stop):
    """Check SW0088 fade and APP observations inside this insert and UART generation only."""
    begin = selection["start_us"]
    stop = min(stop, start + selection["stop_us"] - begin)
    limit = begin + stop - start
    probes = selection["probes"]
    needed = ("sync.display", "fade.tab.start", "anim.step", "fade.sample", "fade.window",
              "fade.mode.dest", "fade.tab.dest", "cluster.context", "sync.focus")
    missing = [key for key in needed if probes[key] is None]
    if app22 is None:
        missing.append("app.event")
    rows = {k: [r for r in probes[k] or [] if begin < r["us"] < limit] for k in needed}
    delays = {k: [r["us"]-begin for r in v] for k, v in rows.items()}
    channels = None if app22 is None else [
        dict(queue=e["queue"], n=e["n"], delay_us=e["us"]-begin) for e in app22 if begin < e["us"] < limit]
    # SW0088, two 150 ms ramps separated by 100 ms. See docs/evidence/F3-fade.md.
    steps = []
    for r in rows["anim.step"]:
        t = r["elapsed_ms"]
        steps.append(dict(delay_us=r["us"]-begin, elapsed_ms=t, margin_ms=max(min(t-4, 146-t), min(t-254, 396-t))))
    display = [start+r["us"]-begin for r in rows["sync.display"] if r["value"] == 176]
    if len(rows["sync.display"]) != 1:
        display = []
    focus = [start+r["us"]-begin for r in rows["sync.focus"] if r["value"] == 1]
    result = dict(stage="incomplete", missing_probes=missing, guest_steps=steps,
                  samples=[r["value"] for r in rows["fade.sample"]],
                  window_us=delays["fade.window"], window_values=[r["value"] for r in rows["fade.window"]],
                  mode_us=delays["fade.mode.dest"], tab_us=delays["fade.tab.dest"], app22=channels,
                  context_us=delays["cluster.context"], focus1_us=[t-start for t in focus],
                  confirmation=bc_confirmation(events, start, stop, display, focus))
    if missing:
        return result

    def values(k):
        return [r["value"] for r in rows[k]]

    if not rows["sync.display"]:
        return dict(result, stage="no_display")
    if selection["context_before"] is None:
        return result
    if selection["context_before"] != 32:
        return dict(result, stage="not_from_audio")
    if (values("sync.display") != [176] or len(rows["fade.tab.start"]) != 1
            or values("fade.tab.dest") != [1] or not focus or not steps
            or not delays["sync.display"][0] < delays["fade.tab.start"][0] < result["tab_us"][0]
            < result["focus1_us"][0]):
        return result
    samples, gates = rows["fade.sample"], rows["fade.window"]
    if (not samples or len(samples) != len(gates) or steps[-1]["elapsed_ms"] < 400
            or samples[0]["value"] != 1 or samples[-1]["value"] != 1
            or samples[-1]["us"] <= rows["anim.step"][-1]["us"]):
        return result
    previous = rows["fade.tab.start"][0]["us"]
    for sample, gate in zip(samples, gates):
        if not previous < sample["us"] < gate["us"]:
            return result
        step = next((s for s in reversed(steps) if s["delay_us"] < sample["us"]-begin), None)
        if (not 0 <= sample["value"] <= 1 or gate["value"] != int(0.02 < sample["value"] < 0.98)
                or gate["value"] != int(step is not None and step["margin_ms"] >= 0)):
            return dict(result, stage="inconsistent")
        previous = gate["us"]
    hits = [t for t, w in zip(result["window_us"], result["window_values"]) if w == 1]
    if (not hits and not any(s["margin_ms"] >= 0 for s in steps)
            and not channels and not result["mode_us"] and not result["context_us"]):
        result["stage"] = "window_skipped"
    elif (hits and any(s["margin_ms"] >= 0 for s in steps)
          and set(values("fade.mode.dest")) == {1} and values("cluster.context") == [177]
          and sorted(e["queue"] for e in channels) == [0, 2, 6]
          and hits[0] < result["mode_us"][0] < channels[0]["delay_us"]
          and result["tab_us"][0] < channels[0]["delay_us"]
          and channels[-1]["delay_us"] < result["context_us"][0] < result["focus1_us"][0]):
        result["stage"] = "context_written"
    else:
        result["stage"] = "inconsistent"
    if result["stage"] in ("window_skipped", "context_written") and "J285" in result["confirmation"]:
        expected = int(result["stage"] == "context_written")
        result["confirmation"]["j285_matches_stage"] = result["confirmation"]["J285"]["byte2"] == expected
    return result


def group(click):
    if not click:
        return "no_unique_click"
    if click["marker"] == "menus.jsonl":
        return "align_beat"
    return "heartbeat_marker" if click["marker"] else "unmarked"


def summarize(rows):
    ages = [r["phase"]["J285"]["heartbeat_age_us"] for r in rows]
    ages = [a for a in ages if a is not None]
    exchanges = [r["wire"] for r in rows]
    return dict(inserts=len(rows), j285_age_range_us=[min(ages), max(ages)] if ages else None,
                tx=sum("packets" in e for e in exchanges),
                with_reply=sum(e["status"] == "reply_observed" for e in exchanges),
                with_retry=sum(bool(e.get("retries")) for e in exchanges),
                reply_over_attempt=sum(e.get("attempt_margin_us", 0) < 0 for e in exchanges),
                response_before_reply=sum(e.get("response_order") == "before_reply" for e in exchanges),
                matching_200=sum(r["rudi_200_us"] is not None for r in rows),
                context_written=sum(bool(r["display"]["writes_us"]["cluster.context"]) for r in rows),
                ordered_fade=sum(r["display"]["stage"] == "context_written" for r in rows),
                stable_pairs=sum(r["display"]["stable_pair"] is True for r in rows),
                restored_bc=sum((r["display"]["first_a1"] or {}).get("comparison") == "restored" for r in rows),
                sync_accepted=sum(r["sync"]["outcome"] == "accepted" for r in rows),
                sync_confirmed=sum(r["sync"]["confirmed_change"] for r in rows))


def analyze(root):
    retention.check_run(root)
    before = snapshot(root)
    browser = fade.load(root, "browser")
    with retention.reader(root / "lifecycle.trace") as trace:
        origin = int(trace.readline().split()[1])
    end = sync.observation_end(root)
    rudi, status = sync.read_rows(root / "rudi-browser.jsonl")
    if (not end or end <= origin or fade.load(root, "experiment")["args"]["name"] != root.name
            or status != "ok" or browser["running"] is not False or browser["run"] != root.name
            or not browser["instance"] or browser["source"] != "P3853 BrowserFpk"
            or any(r.get("instance") != browser["instance"] or r.get("run") != root.name
                   or not browser["started_us"] <= r["host_us"] <= browser["stopped_us"] for r in rudi)):
        raise ValueError("Missing or mixed BrowserFpk evidence")
    samples, sample_status = sync.read_rows(root / "fpk-samples.jsonl", samples=True)
    if sample_status != "ok":
        raise ValueError(f"FPK samples: {sample_status}")
    strict = sync.analyze(root)
    requests = strict["rudi"]["requests"]
    clicks, unmatched, unclicked = click_trace(root, browser, {s["host_us"]: s for s in samples}, requests)
    events, beats, controls, suffix, prefix = serial(root, origin)
    report = dict(run=root.name, instance=browser["instance"], origin_us=origin, observation_end_us=end,
                  clock="host CLOCK_MONOTONIC", status="observations" if requests else "no_inserts",
                  limits_us=dict(attempt=sync.ATTEMPT_US, total=2*sync.ATTEMPT_US,
                                 heartbeat=sync.BEAT_US, display=sync.STATUS_US),
                  unmatched_clicks=unmatched, markers_without_click=unclicked, controls=controls,
                  rstp={s: v["rstp"] for s, v in strict["uart"].items()},
                  uart_errors={s: v["errors"] for s, v in strict["uart"].items()},
                  suffix_ack_candidates_available=suffix, p3853_prefix_sqn_counts=prefix,
                  interpretation="Observational groups only. Suffix ACKs are diagnostic. "
                  "Only sync can confirm a change. A different A1 does not identify media.",
                  selections=[])
    if requests:
        analysis = fade.analyze(root)
        if analysis["origin_us"] != origin or analysis["end_us"] != end-origin:
            raise ValueError("Inconsistent observation clocks")
        report.update(bc_reference=analysis["bc_reference"], image_issues=analysis["image_issues"])
        app22 = app22_trace(root, origin) if any(r["context"] == 176 for r in requests) else None
        targets = {r["host_us"]: r for r in requests}
        lines = {r["host_us"]: i for i, r in enumerate(rudi, 1)
                 if r.get("path") == "/mmidisplayrequests" and r.get("command") == "insert"}
        for selection in analysis["selections"]:
            start = origin + selection["start_us"]
            stop = origin + selection["stop_us"]
            request = targets[start]
            retrieve = request["retrieve"]
            if retrieve.get("window_end_us") is not None:
                stop = min(stop, retrieve["window_end_us"])
            click = clicks.get(start)
            sample = next((s for s in reversed(samples) if s["host_us"] < start), None)
            context = request["context"]
            replies, response = responses(rudi, request, stop)
            uart_stop = min((origin + e["from_origin_us"] for side in controls.values() for e in side
                             if e["kind"] in ("rstp_init", "init")
                             and start <= origin + e["from_origin_us"] < stop), default=stop)
            delay = response-start if response is not None else None
            row = dict(session=request["sessionId"], request=request["requestId"], menu=selection["menu"],
                       connection=request["connection"], insert_us=start, insert_line=lines[start],
                       click=click, group=group(click), ready=sample["ready"] if sample else None,
                       sample_age_us=start-sample["host_us"] if sample else None,
                       phase=phase(selection["start_us"], beats, selection["displays"], controls),
                       retrieve=retrieve, insert_201=request["insert_201"], rudi_200_us=delay,
                       observed_responses=replies, uart_window_us=uart_stop-start,
                       budget_margin_us=2*sync.ATTEMPT_US-delay if delay is not None else None,
                       wire=exchange(events, start, uart_stop, context,
                                     response if response and response < uart_stop else None),
                       display=display_trace(selection),
                       sync=dict(outcome=request["outcome"], uart=request["uart"]["status"],
                                 confirmed_change=selection["confirmed_by_sync"]))
            if context == 176:
                row["bc_return"] = bc_return(selection, app22, events, start, uart_stop)
            report["selections"].append(row)
    rows = report["selections"]
    report["summary"] = summarize(rows)
    report["groups"] = {group: summarize([r for r in rows if r["group"] == group])
                        for group in sorted({r["group"] for r in rows})}
    if before != snapshot(root):
        raise ValueError("Recording changed during analysis")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("run", help="Closed Linux run ID or directory")
    name = parser.parse_args().run
    try:
        root = RUNS / name if re.fullmatch(r"L[0-9]{3,5}", name) else Path(name)
        print(json.dumps(analyze(root), indent=2, allow_nan=False))
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, struct.error) as error:
        parser.error(str(error))
