"""Audit simulated J285 buttons offline (K3, E, compact, scroll, or individual requests).

Host microseconds are relative to lifecycle.trace's origin. KSS sample_ms is
virtual time. Scroll compares page regions at rest in a paired BC context.
No HMI probe carries a vehicle command ID or names a destination page.
"""
import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path
import re

import numpy as np

if __package__:
    from . import civil_time, menus, proof, retention, sync
else:
    import civil_time, menus, proof, retention, sync


CODES = dict(right=2, left=3, up=4, down=5, ok=7, view=35)
BACKGROUND = ("gss.mfl", "ipc.mfl", "rte.mfl", "key.view.guard")
READ = ("key.mfl", "key.convert", "key.hmi")
KEYS = READ + ("key.view.code", "key.view.release", "key.sync.1", "key.sync.2")
WINDOW_US = 25_000_000
QUIET_US = 5_000_000
SCENARIOS = ("E", "compact", "scroll")
# Visually annotated Classic title, same BGR bytes in L093, L105 and L106 seq1v0.
DATE_TITLE = "9633ee9e69e7f66ef4d4bf53557549119c625fbcecd73cb9ce9c70f0454ab49f"
PAGE_BOXES = (civil_time.AREAS["title"][0], (716, 376, 1204, 571))
INPUT = dict(spi="run", ignition="1", mfl="True", vehicle_input="True", mfl_key="None")
SAMPLE = re.compile(r"KSS instruments us=(?P<us>\d+) virtual_ms=(?P<virtual_ms>\d+) "
                    r"sample_ms=(?P<sample_ms>\d+) speed=(?P<speed>-?\d+) rpm=(?P<rpm>-?\d+) "
                    r"seq=(?P<seq>\d+) command=(?P<command>\d+)\n")
WHEEL = re.compile(r"KSS wheel sample_ms=(?P<sample_ms>\d+) key=(?P<key>\d+) "
                   r"seq=(?P<seq>\d+) command=(?P<command>\d+)\n")


def kss(path, origin, issues):
    """Only acknowledged samples appear here. The timeline omits wheel rows."""
    instruments, wheels = defaultdict(list), defaultdict(list)
    if not path.is_file():
        issues.append("Missing qemu.log")
        return instruments, wheels
    with path.open("rb") as stream:
        for line_no, line in enumerate(stream, 1):
            if not line.startswith((b"KSS instruments", b"KSS wheel")):
                continue
            pattern = WHEEL if line.startswith(b"KSS wheel") else SAMPLE
            match = pattern.fullmatch(line.decode(errors="replace"))
            if not match or int(match["seq"]) > 255:
                issues.append(f"Malformed KSS row at line {line_no}")
                continue
            row = {k: int(v) for k, v in match.groupdict().items()}
            if pattern is WHEEL:
                wheels[row["command"]].append(row)
            else:
                row["us"] -= origin
                instruments[row["command"]].append(row)
    return instruments, wheels


def transport(req, stop, acks, samples, wheels):
    seq, key = req["seq"], req.get("key")
    issued, received = req["issued_us"], req["us"]
    speed, rpm = req["speed_kmh"], req["tach_rpm"]
    valid = (type(seq) is int and 0 < seq <= 0xffffffff and isinstance(req["instance"], str) and req["instance"]
             and type(speed) is int and 0 <= speed <= 300 and type(rpm) is int and 0 <= rpm <= 8000
             and ("key" not in req or key in CODES)
             and 0 <= issued <= received < stop and received - issued <= 2_500_000)
    ack = None
    if (len(acks) == 1 and received <= acks[0]["us"] < stop and ("key" in req) == ("key" in acks[0])
            and all(type(acks[0].get(k)) is type(req.get(k)) and acks[0].get(k) == req.get(k)
                    for k in ("instance", "seq", "speed_kmh", "tach_rpm", "key"))):
        ack = acks[0]["us"]
    first = samples[0]["us"] if samples else None
    instruments_ok = (first is not None and received <= first < stop
                      and all((s["speed"], s["rpm"]) == (speed, rpm) for s in samples))

    def edge(index, code):
        if len(wheels) <= index or wheels[index]["key"] != code:
            return None
        row = wheels[index]
        matched = [s for s in samples if (s["sample_ms"], s["seq"]) == (row["sample_ms"], row["seq"])]
        if len(matched) == 1 and received <= matched[0]["us"] < stop:
            return dict(code=code, spi_seq=row["seq"], sample_ms=row["sample_ms"], us=matched[0]["us"])

    press = edge(0, CODES[key]) if key in CODES else None
    release = edge(1, 0) if press else None
    pair = bool(len(wheels) == 2 and press and release and press["us"] < release["us"]
                and release["sample_ms"] - press["sample_ms"] >= 100)
    delivered = bool(valid and instruments_ok and ack is not None and first <= ack
                     and (pair and release["us"] <= ack if key else not wheels))
    return dict(seq=seq, instance=req["instance"], key=key, speed_kmh=speed, tach_rpm=rpm,
                issued_us=issued, request_us=received, ack_us=ack, first_kss_us=first,
                wheel_codes=[w["key"] for w in wheels], press=press, release=release,
                transport_verified=delivered)


def scenario_matches(trial, run, commands, origin):
    key = trial.get("parameters", {}).get("key")
    zero = dict(speed_kmh=0, tach_rpm=0)
    if trial.get("scenario") == "E":
        plan = [zero, dict(zero, key=key), zero]
    elif trial.get("scenario") == "scroll" and key in ("down", "up"):
        reverse = {"down": "up", "up": "down"}[key]
        plan = [zero, dict(zero, key=key), zero, dict(zero, key=reverse), zero]
        params = trial["parameters"]
        records = trial.get("records", [])
        if (params.get("pace") is not False or params.get("run") != run or params.get("scenario") != "scroll"
                or not 30 <= params.get("dwell", 0) <= 600
                or any(r["issue_us"] < r["due_us"] for r in records)
                or any(b["due_us"] != max(a["issue_us"] + round(params["dwell"]*1e6), a["ack_seen_us"] + QUIET_US)
                       for a, b in zip(records, records[1:]))):
            return False
    elif trial.get("scenario") == "compact" and key == "view":
        targets = [(72, 0), (72, 2200), (118, 2200), (118, 3300), (120, 3300),
                   (130, 3300), (140, 3300), (118, 3300), (0, 0)]
        press = dict(zero, key=key)
        plan = [zero, press, zero, *(dict(speed_kmh=v, tach_rpm=r) for v, r in targets), press, zero]
    else:
        return False
    records = trial.get("records", [])
    return (trial.get("run") == run and trial.get("status") == "delivered"
            and trial.get("clock") == "CLOCK_MONOTONIC" and trial.get("source") == "SIMULATED"
            and key in CODES and trial.get("plan") == plan and len(records) == len(commands) == len(plan)
            and all(r.get("seq") == c["seq"] == i and r.get("instance") == c["instance"]
                    and r.get("target") == target and all(c[k] == target.get(k) for k in (*zero, "key"))
                    and c["ack_us"] is not None and "issue_us" in r and "ack_seen_us" in r
                    and r["issue_us"] <= origin + c["issued_us"] <= origin + c["ack_us"] <= r["ack_seen_us"]
                    for i, (r, c, target) in enumerate(zip(records, commands, plan), 1)))


def coverage(events, totals):
    result = {}
    for name in BACKGROUND + KEYS:
        rows, total = events[name], totals.get(name, {})
        complete = (total.get("count") == len(rows) and total.get("translations", 0) > 0
                    and total.get("mismatches") == 0
                    and all(e.get("n") == n for n, e in enumerate(rows, 1)))
        result[name] = dict(total, recorded=len(rows), complete=complete)
    return result


def firmware(events, probes, start, stop, press):
    hits = {k: [e["us"] for e in events[k] if start <= e["us"] < stop] for k in KEYS}
    activity = {k: sum(start <= e["us"] < stop for e in events[k]) for k in BACKGROUND}
    # A time-ordered candidate can precede the final SPI ACK. No probe carries
    # the request sequence, so even this chain cannot establish causality.
    observed = next((t for t in hits["key.hmi"] if press and t >= press["us"]), None)
    cursor = press["us"] if press else None
    for k in READ:
        if cursor is None or not probes[k]["complete"]:
            cursor = None
            break
        cursor = next((t for t in hits[k] if t >= cursor), None)
    return dict(background_counts=activity, key_events_us=hits, first_hmi_after_press_us=observed,
                candidate_hmi_us=cursor)


def page_image(bgr, capture):
    """Fingerprint the title and lower content. Neither region includes a clock or the music bar."""
    regions = []
    for x, y, right, bottom in PAGE_BOXES:
        crop = bgr[y:bottom, x:right]
        white = np.packbits((crop >= 128).all(axis=2))
        regions.append((sha256(crop.tobytes()).hexdigest(), int.from_bytes(white.tobytes(), "little")))
    reading = proof.reading({}, capture, proof.angles_for(0, 0))
    rest = bool(reading and all(abs(v) <= proof.TOLERANCE_DEG for v in reading["error_deg"].values()))
    return dict(state=tuple(a for a, _ in regions), masks=tuple(b for _, b in regions), at_rest=rest)


def pixels(directory, events, origin, end, instance, issues, pages=None):
    rejected = Counter()
    pubs = proof.publications(directory, events, origin, end, rejected)
    rasters = proof.rasters(directory, pubs, origin, instance, issues)
    latches = {}
    for p in sorted(pubs.values(), key=lambda p: p["published_us"]):
        frame = rasters.get(p["sha256"])
        if not frame or frame["crc32"] != p["crc32"]:
            rejected["unverified_pixels"] += 1
            continue
        item = latches.setdefault(p["latch"], dict(latch=p["latch"], us=p["us"], frame=p["latch_frame"],
                                                   published_us=p["published_us"], file=frame["file"],
                                                   rgb_sha256=frame["rgb_sha256"]))
        if pages is not None:
            sha = p["sha256"]
            if item.get("sha256", sha) != sha:
                raise ValueError(f"Conflicting publications for latch {p['latch']}")
            if sha not in pages:
                pages[sha] = page_image(civil_time.read_bgr(directory, frame), frame)
            item.update(sha256=sha, crc32=p["crc32"])
    return list(latches.values()), dict(rejected)


def visibility(samples, start, stop, stimulus, hmi):
    prior = [p for p in samples if p["published_us"] < start and start - p["us"] <= proof.MAX_AGE_US]
    new = [p for p in samples if stimulus < p["us"] and p["published_us"] < stop]
    before = prior[-1] if prior else None
    after = [p for p in new if hmi is not None and p["us"] > hmi]
    changed = next((p for p in new if before and p["rgb_sha256"] != before["rgb_sha256"]), None)

    def stable(a, b):
        return (a["latch"] + 1 == b["latch"] and 0 < b["us"] - a["us"] <= proof.MAX_AGE_US
                and a["rgb_sha256"] == b["rgb_sha256"])

    # Two distinct latches can share pixels. Multiple publications of one cannot suffice.
    pair = next(([a["latch"], b["latch"]] for a, b in zip(after, after[1:])
                 if before and a["rgb_sha256"] != before["rgb_sha256"] and stable(a, b)), None)
    return dict(baseline=before, stable_baseline=len(prior) >= 2 and stable(*prior[-2:]),
                new_latches=len(new), first_new=new[0] if new else None,
                first_after_hmi=after[0] if after else None, changed_pair_after_hmi=pair,
                rgb_changed=bool(changed) if before and new else None, first_changed=changed,
                ui_effect="unverified")


def scroll_window(samples, pages, presents, command, hmi):
    """Distinguish terminal pairs from continuous coverage, including late publications."""
    start, stop = command["issued_us"], command["window_end_us"]
    left = start-QUIET_US
    prior = [p for p in samples if left <= p["us"] and p["published_us"] < start]
    current = [p for p in samples if start <= p["us"] and p["published_us"] < stop]
    observed = prior + current
    seen = {p["latch"] for p in observed}
    missing = [p["latch"] for p in presents if left <= p["us"] < stop and p["latch"] not in seen]

    def page(p):
        return pages[p["sha256"]]

    def state(p):
        return page(p)["state"]

    def pair(a, b):
        return (a["latch"]+1 == b["latch"] and 0 < b["us"]-a["us"] <= proof.MAX_AGE_US
                and page(a)["at_rest"] and page(b)["at_rest"] and state(a) == state(b))

    def terminal(rows, limit):
        if len(rows) < 2 or not pair(*rows[-2:]) or limit-rows[-2]["us"] > proof.MAX_AGE_US:
            return None
        a, b = rows[-2:]
        title, body = state(b)
        return dict(latches=[a["latch"], b["latch"]], frame=b["frame"], us=b["us"],
                    published_us=b["published_us"], file=b["file"], sha256=b["sha256"],
                    crc32=b["crc32"], title_sha256=title, body_sha256=body, date_title=title == DATE_TITLE)

    before, after = terminal(prior, start), terminal(current, stop)
    times = [left, *(p["us"] for p in observed), stop]
    gap = max(b-a for a, b in zip(times, times[1:]))
    rest = bool(observed) and all(page(p)["at_rest"] for p in observed)
    complete = bool(command["full_window"] and rest and not missing and gap <= proof.MAX_AGE_US
                    and all(b["latch"] == a["latch"]+1 for a, b in zip(observed, observed[1:])))
    quiet = bool(before and all(state(p) == state(prior[-1]) for p in prior))
    out = dict(seq=command["seq"], key=command["key"], before=before, after=after,
               start_us=start, stop_us=stop, complete=complete, quiet=quiet, at_rest=rest,
               missing_or_late=missing, max_gap_us=gap, new_latches=len(current),
               unchanged=None, changed_pair=None, after_hmi=None)
    if not before or not after:
        return out
    a, b = prior[-1], current[-1]
    changed = [p for p in current if state(p) != state(a)]
    out["unchanged"] = quiet and not changed
    out["first_change_us"] = changed[0]["us"] if changed else None
    diff = [(x ^ y).bit_count() for x, y in zip(page(a)["masks"], page(b)["masks"])]
    out["changed_white_pixels"] = dict(title=diff[0], lower_body=diff[1])
    # Require a nonempty new title and a shape change in both regions.
    # A minute tick, a fading label alone or a single changed pixel cannot qualify.
    if (not quiet or not changed or min(diff) < 64 or page(b)["masks"][0].bit_count() < 64
            or not command["press"] or changed[0]["us"] <= command["press"]["us"]):
        return out
    final = next((i for i, (p, q) in enumerate(zip(current, current[1:]))
                  if state(p) == state(b) and pair(p, q)), None)
    if final is None or any(state(p) != state(b) for p in current[final:]):
        return out
    if any(pair(p, q) and state(p) != state(a) for p, q in zip(current[:final], current[1:])):
        return out
    first = current[final]
    out.update(changed_pair=[first["latch"], first["latch"]+1], first_settled_us=first["us"],
               press_to_settled_us=first["us"]-command["press"]["us"],
               hmi_to_change_us=changed[0]["us"]-hmi if hmi is not None else None,
               after_hmi=changed[0]["us"] > hmi if hmi is not None else None)
    return out


def scroll_hmi(events, commands, probes):
    complete = bool(probes and all(probes[name]["complete"] for name in READ))
    steps = []
    for c in commands:
        start, stop = c["issued_us"], c["window_end_us"]
        chain = [[e for e in events[k] if start <= e["us"] < stop] for k in READ]
        step = dict(seq=c["seq"], key=c["key"], counts=dict(zip(READ, map(len, chain))), hmi_us=None)
        if c["press"] and all(len(rows) == 1 for rows in chain):
            mfl, convert, hmi = (rows[0] for rows in chain)
            step.update(code=mfl.get("rdi"), edge=mfl.get("rsi"), converted=convert.get("rsi"),
                        delivered=hmi.get("rsi"), mfl_us=mfl["us"], convert_us=convert["us"],
                        observed_hmi_us=hmi["us"])
            if (complete and c["transport_verified"] and c["press"]["us"] <= mfl["us"] <= convert["us"] <= hmi["us"]
                    and mfl["n"] == convert["n"] == hmi["n"] and step["code"] == c["press"]["code"]
                    and step["edge"] == 1 and step["converted"] == step["delivered"]
                    and type(step["delivered"]) is int and step["delivered"] > 0):
                step["hmi_us"] = hmi["us"]
                step["press_to_hmi_us"] = hmi["us"]-c["press"]["us"]
        steps.append(step)
    # The probes also have to be quiet between the windows, including after release.
    counts = {k: len(events[k]) for k in READ}
    distinct = {s["delivered"] for s in steps if s["hmi_us"] is not None}
    return dict(complete_probes=complete, counts=counts, steps=steps,
                two_distinct_presses=len(distinct) == 2 and all(count == 2 for count in counts.values()),
                release_at_hmi="unverified")


def scroll_context(directory, events, commands, origin):
    """Local BC observations only. The raw UART exchange has a separate audit."""
    rows, status = sync.read_rows(directory / "fpk-samples.jsonl", samples=True)
    evidence = []
    left, right = commands[0]["issued_us"]-QUIET_US, commands[-1]["window_end_us"]
    interrupted = [e["us"] for e in events["main.hide"] if left <= e["us"] < right]
    for name in ("cluster.context", "main.active", "main.ready", "main.match"):
        field, value = ("rsi", 177) if name == "cluster.context" else ("value", 1)
        interrupted.extend(e["us"] for e in events[name] if left <= e["us"] < right and e.get(field) != value)
    # Check the tail as well. A truncated file may contain an apparently valid
    # last display sample just before the fifth command.
    history, unpaired, uncertain, times = [], [], [], [left]
    for r in rows:
        stamp = r["host_us"]-origin
        if stamp >= right:
            break
        advancing = menus.advancing(history, r, "BC", r["host_us"])
        if stamp >= left:
            times.append(stamp)
            if not menus.paired(r, "BC", r["host_us"]):
                unpaired.append(stamp)
            elif not advancing:
                uncertain.append(stamp)
    times.append(right)
    gap = max(b-a for a, b in zip(times, times[1:]))
    for c in commands:
        stamp = c["issued_us"]

        def last(name, field):
            return next((e.get(field) for e in reversed(events[name]) if e["us"] < stamp), None)
        show, hide = last("main.show", "us"), last("main.hide", "us")
        ready = [last("main."+k, "value") for k in ("active", "ready", "match")]
        context = last("cluster.context", "rsi")
        before = [r for r in rows if r["host_us"] <= origin+stamp]
        history = []
        for r in before:
            menus.advancing(history, r, "BC", r["host_us"])
        focused = bool(before and menus.advancing(history, before[-1], "BC", origin+stamp))
        evidence.append(dict(seq=c["seq"], show_us=show, hide_us=hide, active_ready_match=ready,
                             context=context, advancing_bc=focused,
                             ready=bool(focused and show is not None and (hide is None or show > hide)
                                        and ready == [1, 1, 1] and context == 177)))
    return dict(samples=status, at_issue=evidence, interrupted_us=sorted(interrupted), unpaired_us=unpaired,
                advancement_unconfirmed_us=uncertain, max_gap_us=gap,
                ready=not interrupted and not unpaired and gap < sync.STATUS_US and all(e["ready"] for e in evidence))


def scroll_report(directory, result, events, samples, pages):
    commands = result["commands"]
    out = dict(transport_verified=result["transport_verified"], paired_observation=False,
               limits=["No key probe carries the vehicle sequence. Only KSS identifies the release.",
                       "FPK status samples are local observations, not a reconstruction of both UART streams.",
                       "Read the destination image independently to identify its text, direction and adjacency."])
    if len(commands) != 5 or not result["transport_verified"]:
        return dict(out, issue="Expected five verified commands in the same instance")
    origin = result["origin_us"]
    try:
        retention.check_run(directory)
        if proof.load(directory / "run.json")["options"]["name"] != directory.name:
            return dict(out, issue="Wrong scroll archive identity")
        with retention.reader(directory / "lifecycle.trace") as stream:
            stream.seek(max(0, stream.seek(0, 2)-128))
            if int(stream.read().splitlines()[-1].split()[1]) < origin + result["end_us"]:
                return dict(out, issue="Incomplete lifecycle interval")
        out["menu"] = scroll_context(directory, events, commands, origin)
    except (OSError, KeyError, TypeError, ValueError, RuntimeError) as exc:
        out["menu"] = dict(ready=False, issue=str(exc))
    hmi = out["hmi"] = scroll_hmi(events, commands, result["probes"])
    if not samples:
        return dict(out, issue="No verified published latches")
    windows = [scroll_window(samples, pages, events["gpu.present"], c, step["hmi_us"])
               for c, step in zip(commands, hmi["steps"])]
    controls = all(w["unchanged"] for w in windows[::2])
    changes = all(w["changed_pair"] for w in windows[1::2])
    endpoints = [w[k] for w in windows for k in ("before", "after")]
    returned = False
    if controls and changes and all(endpoints):
        states = [(p["title_sha256"], p["body_sha256"]) for p in endpoints]
        home, away = states[0], states[3]
        returned = (home[0] == DATE_TITLE and home[0] != away[0]
                    and states == [home]*3 + [away]*4 + [home]*3)
    # A longer dwell can leave time outside both the 25 s response window
    # and the five seconds of quiet immediately before the next request.
    outside = []
    for a, b in zip(windows, windows[1:]):
        left, right = a["stop_us"], b["start_us"]-QUIET_US
        if not a["after"] or left >= right:
            continue
        expected = a["after"]["title_sha256"], a["after"]["body_sha256"]
        stable = {p["latch"] for p in samples if left <= p["us"] and p["published_us"] < right
                  and pages[p["sha256"]]["at_rest"] and pages[p["sha256"]]["state"] == expected}
        outside.extend(p["latch"] for p in events["gpu.present"] if left <= p["us"] < right and p["latch"] not in stable)
    series = [p for p in samples if windows[0]["start_us"]-QUIET_US <= p["us"] < windows[-1]["stop_us"]]
    continuous = all(b["latch"] == a["latch"]+1 and 0 < b["us"]-a["us"] <= proof.MAX_AGE_US
                     for a, b in zip(series, series[1:]))
    covered = all(w["complete"] for w in windows) and not outside and continuous
    out["a1"] = dict(windows=windows, boxes=PAGE_BOXES, controls_unchanged=controls,
                     both_changed=changes, observed_round_trip=returned, between_window_exceptions=outside,
                     uninterrupted=covered)
    out["paired_observation"] = bool(not result["issues"] and covered and returned and out["menu"]["ready"]
                                     and not out["menu"]["advancement_unconfirmed_us"]
                                     and hmi["two_distinct_presses"] and all(w["after_hmi"] for w in windows[1::2]))
    return out


EDGE_PROBES = ("key.mfl", "key.convert", "key.sync.2", "key.hmi")


def edge_trace(directory, result, events, totals):
    """Match the four PC probes and APP dispatches to this launch and timeline."""
    from struct import unpack_from
    if __package__:
        from .loader import DISPATCH_SITES
    else:
        from loader import DISPATCH_SITES

    retention.check_run(directory)
    origin, end = result["origin_us"], result["end_us"]
    run = proof.load(directory / "run.json")
    marks = [t for t, name in proof.load(directory / "host.json") if name == "observation.end"]
    sites = proof.load(directory / "sites.json")
    with retention.reader(directory / "lifecycle.sites") as stream:
        binary = stream.read()
    if (run["options"]["name"] != directory.name or marks != [origin + end]
            or len(binary) != 4 + 30*len(sites) or unpack_from("<I", binary)[0] != len(sites)
            or sha256(binary).hexdigest() != run["sha256"]["lifecycle.sites"]):
        raise ValueError("Unbound wheel trace")
    expected = DISPATCH_SITES | {
        "key.mfl": (0x1d01bd9, ("rdi", "rsi")), "key.convert": (0x1d02052, ("rsi",)),
        "key.sync.2": (0x1d0036e, ("rax",)), "key.hmi": (0x1d00442, ("rsi",))}
    indices = {}
    registers = "rax rbx rcx rdx rdi rsi rsp r8 r9 r11 r12 r13 r14 r15".split()
    for i, site in enumerate(sites):
        name = site["label"]
        if name not in expected:
            continue
        va, regs = expected[name]
        codes = bytes(registers.index(r)+1 for r in regs).ljust(6, b"\0")
        if (site["regs"] != list(regs) or site["va"] != va or name in indices.values()
                or unpack_from("<II16x6s", binary, 4+30*i) != (va, site["pa"], codes)):
            raise ValueError(f"Inconsistent wheel probe {name}")
        indices[str(i).encode()] = name
    if set(indices.values()) != expected.keys():
        raise ValueError("Incomplete wheel or APP layout")

    # Join by the per-site ordinal, never by file order across vCPUs.
    pending = {name: {r["n"]: r for r in events[name]} for name in expected}
    if any(len(pending[k]) != len(events[k]) for k in expected):
        raise ValueError("Duplicate wheel probe ordinal")
    summaries = set()
    with retention.reader(directory / "lifecycle.trace") as stream:
        if stream.readline().split()[:2] != [b"origin", str(origin).encode()]:
            raise ValueError("Wheel origin disagrees with timeline")
        for line in stream:
            kind, index, *values = line.split()
            if kind == b"origin":
                raise ValueError("Multiple wheel trace origins")
            if kind == b"end":
                if values or int(index) < origin + end or stream.readline():
                    raise ValueError("Wheel trace does not cover the observation")
                break
            name = indices.get(index)
            if name is None or kind == b"boot":
                continue
            if kind == b"sum":
                count, last, translated, mismatches = map(int, values)
                summary = dict(count=count, last_us=last-origin if count else None,
                               translations=translated, mismatches=mismatches)
                if (name in summaries or summary != totals[name] or mismatches or translated <= 0
                        or count != len(events[name]) or pending[name]
                        or last != (origin + events[name][-1]["us"] if count else 0)):
                    raise ValueError(f"Incomplete wheel coverage for {name}")
                summaries.add(name)
                continue
            stamp, cpu, n = map(int, values[:3])
            row = dict(name=name, us=stamp-origin, cpu=cpu, n=n)
            row.update(zip(expected[name][1], (int(v, 16) for v in values[3:]), strict=True))
            if (kind != b"pc" or name in summaries or not 1 <= n <= len(events[name])
                    or row != pending[name].pop(n, None) or not 0 <= cpu < 8):
                raise ValueError(f"Unmatched {name} row")
    if summaries != expected.keys():
        raise ValueError("Missing wheel summaries")

    # A stack can migrate. Only use four consecutive entries on the same stack.
    stacks = defaultdict(list)
    for name in DISPATCH_SITES:
        for row in events[name]:
            stacks[row["rsp"]].append(row)
    for stack, rows in stacks.items():
        rows.sort(key=lambda e: e["us"])
        for i, e in enumerate(rows):
            if not stack or e["name"] != "app.event" or e["r13"] or e["rax"] != 764:
                continue
            call = rows[i:i+4]
            if (tuple(x["name"] for x in call) != tuple(DISPATCH_SITES)
                    or (i and rows[i-1]["us"] == e["us"])
                    or (i+4 < len(rows) and rows[i+4]["us"] == call[-1]["us"])):
                continue
            _, target, handler, ret = call
            if (not target["rcx"] and target["r8"] == 10 and not handler["r13"] and not ret["r13"]
                    and all(a["us"] < b["us"] for a, b in zip(call, call[1:]))):
                yield dict(event_n=e["n"], target_n=target["n"], handler_us=handler["us"], return_us=ret["us"])


def edge_step(command, hits, calls):
    """Describe timings, without assuming that adjacent codes mean press and release."""
    key = command["key"]
    out = dict(seq=command["seq"], key=key, status="indeterminate", probes=hits)
    if not command["full_window"] or not command["transport_verified"]:
        return out
    if not key:
        out["status"] = "quiet" if not any(hits.values()) else "unexpected_activity"
        return out
    press, release = command["press"]["us"], command["release"]["us"]
    out.update(press_us=press, release_us=release)
    mfl, converted, sync2, hmi = (hits[k] for k in EDGE_PROBES)
    if (len(mfl) != 1 or len(converted) not in (1, 2) or len(converted) != len(sync2) or len(sync2) != len(hmi)
            or mfl[0]["rdi"] != CODES[key] or mfl[0]["rsi"] != 1 or mfl[0]["us"] <= press
            or not command["issued_us"] <= press < release < command["window_end_us"]):
        return out
    chains = out["chains"] = []
    for i, (c, s, h) in enumerate(zip(converted, sync2, hmi)):
        start = mfl[0]["us"] if not i else c["us"]
        matches = [a for a in calls if a["handler_us"] < start and h["us"] < a["return_us"]]
        if (not (mfl[0]["us"] < c["us"] < s["us"] < h["us"]) or s["rax"] != 0
                or c["n"] != s["n"] or s["n"] != h["n"] or c["rsi"] != h["rsi"] or h["rsi"] <= 0
                or len(matches) != 1):
            return out
        chains.append(dict(code=h["rsi"], hmi_us=h["us"], from_press_us=h["us"]-press,
                           from_release_us=h["us"]-release, app764=matches[0]))
    if len(chains) == 1:
        out["status"] = "single_code"
    elif (press < chains[0]["app764"]["handler_us"] and
          chains[0]["app764"]["return_us"] < release < chains[1]["app764"]["handler_us"]):
        out["status"] = "distinct_codes" if hmi[0]["rsi"] != hmi[1]["rsi"] else "repeated_code"
    return out


def edge_report(directory, result, events, totals):
    """Optional evidence only. No HMI probe contains a command sequence or a release bit."""
    calls = list(edge_trace(directory, result, events, totals))
    steps = []
    outside = Counter({k: len(events[k]) for k in EDGE_PROBES})
    for c in result["commands"]:
        hits = {k: [r for r in events[k] if c["issued_us"] <= r["us"] < c["window_end_us"]] for k in EDGE_PROBES}
        outside.subtract({k: len(v) for k, v in hits.items()})
        steps.append(edge_step(c, hits, calls))
    counts = Counter(s["status"] for s in steps)
    clean = (result["firmware_session"] and result["transport_verified"] and not any(outside.values())
             and not counts["indeterminate"] and not counts["unexpected_activity"] and counts["quiet"] > 0)
    return dict(status="observed" if clean else "indeterminate", counts=counts, outside=outside, steps=steps,
                release_at_hmi="unverified",
                limit="KSS edges are timed at SPI acknowledgement. HMI code semantics and page effects are unproven.")


def audit(directory, *, edges=False):
    issues = []
    with (directory / "lifecycle.trace").open("rb") as stream:
        label, stamp, *_ = stream.readline(128).split()
    if label != b"origin":
        raise ValueError("Missing lifecycle origin")
    origin = int(stamp)
    events = defaultdict(list)
    rows = retention.timeline(directory)
    if any(a["us"] > b["us"] for a, b in zip(rows, rows[1:])):
        raise ValueError("Unordered timeline")
    for row in rows:
        events[row["name"]].append(row)
    if len(events["observation.end"]) != 1:
        raise ValueError("Expected one observation.end")
    end = events["observation.end"][0]["us"]
    path = directory / "run.json"
    options = proof.load(path).get("options", {}) if path.is_file() else {}
    guest = str(options.get("synthetic")) == "False"
    if not all(k in options and str(options[k]) == v for k, v in INPUT.items()):
        issues.append("Interactive wheel input not configured")
    vehicle = proof.load(directory / "vehicle.json")
    for row in vehicle:
        row["us"] = row.pop("host_us") - origin
    if vehicle != [e for e in rows if e["name"].startswith("vehicle.")]:
        issues.append("Vehicle log disagrees with timeline")
    requests = [r for r in vehicle if r["name"] == "vehicle.request"]
    for req in requests:
        req["issued_us"] -= origin
    seqs = [r["seq"] for r in requests]
    instance = requests[0]["instance"] if requests else None
    if (seqs != sorted(set(seqs)) or any(r["instance"] != instance for r in requests)
            or any(r["name"] not in ("vehicle.request", "vehicle.spi_ack") or r.get("seq") not in seqs
                   for r in vehicle)):
        issues.append("Rejected, foreign or ambiguous vehicle command")
    instruments, wheels = kss(directory / "qemu.log", origin, issues)
    if set(wheels) - set(seqs) or [c for c in instruments if c] != seqs:
        issues.append("Unexpected or missing KSS command")
    traced = [{k: v for k, v in e.items() if k not in ("name", "n")} for e in events["kss.instruments"]]
    if traced != [s for batch in instruments.values() for s in batch]:
        issues.append("KSS instruments disagree with timeline")
    consistent = not issues
    commands = []
    for i, req in enumerate(requests):
        seq = req["seq"]
        stop = min(end, requests[i + 1]["issued_us"]) if i + 1 < len(requests) else end
        acks = [a for a in vehicle if a["name"] == "vehicle.spi_ack" and a["seq"] == seq]
        command = transport(req, stop, acks, instruments[seq], wheels[seq])
        unchanged = not i or all(req[k] == requests[i - 1][k] for k in ("speed_kmh", "tach_rpm"))
        if not consistent or (req.get("key") and not unchanged):
            command["transport_verified"] = False
        if not command["transport_verified"]:
            issues.append(f"Unverified transport for command {seq}")
        command["window_end_us"] = min(stop, req["issued_us"] + WINDOW_US)
        command["full_window"] = command["window_end_us"] - req["issued_us"] == WINDOW_US
        commands.append(command)

    path = directory / "scenario.json"
    trial = proof.load(path) if path.is_file() else {}
    scenario = trial.get("scenario")
    buttons = [c for c in commands if c["key"] is not None]
    if scenario in SCENARIOS:
        if not scenario_matches(trial, directory.name, commands, origin):
            issues.append(f"Incomplete or inconsistent scenario {scenario}")
    elif buttons and path.is_file():
        issues.append("Wheel request conflicts with scenario")
    verified = bool(buttons) and not issues
    path = directory / "totals.json"
    if not path.is_file():
        issues.append("Missing probe totals")
    totals = proof.load(path) if path.is_file() else {}
    probes = coverage(events, totals) if guest else None
    if not guest:
        issues.append("No confirmed firmware session")
    pages = {} if scenario == "scroll" else None
    try:
        samples, rejected = pixels(directory, events, origin, end, instance, issues, pages)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        issues.append(f"A1 unavailable: {exc}")
        samples = rejected = None
    for c in commands:
        start, stop = c["issued_us"], c["window_end_us"]
        press = c["press"] if c["transport_verified"] else None
        fw = firmware(events, probes, start, stop, press) if guest else None
        c["firmware"] = fw
        stimulus = c["press"]["us"] if c["press"] else start
        c["a1"] = (visibility(samples, start, stop, stimulus, fw and fw["first_hmi_after_press_us"])
                   if samples is not None else None)
    gaps = []
    if buttons:
        if not all(c["full_window"] for c in commands):
            gaps.append("Observation shorter than 25 s")
        if any(not c["firmware"] or c["firmware"]["candidate_hmi_us"] is None for c in buttons):
            gaps.append("No verified sequence of key probes")
        if any(not c["a1"] or not c["a1"]["stable_baseline"] or c["a1"]["new_latches"] < 2 for c in buttons):
            gaps.append("Missing stable A1 baseline or two new verified latches")
        gaps.append("Page, focus and button-specific effect require independent evidence")
    result = dict(run=directory.name, clock="CLOCK_MONOTONIC", origin_us=origin, end_us=end,
                  scenario=scenario, scenario_status=trial.get("status"), input_source="SIMULATED",
                  firmware_session=guest, commands=commands,
                  transport_verified=verified, probes=probes, rejected_publications=rejected,
                  last_render_us=max((e["us"] for e in events["render.result"]), default=None),
                  last_latch_us=max((e["us"] for e in events["gpu.present"]), default=None),
                  m15="PARTIAL" if verified and guest else "FAIL" if buttons or scenario in SCENARIOS else "NOT TESTED",
                  issues=issues, gaps=gaps)
    if scenario == "scroll":
        result["scroll"] = scroll_report(directory, result, events, samples, pages)
    if edges:
        try:
            result["edges"] = edge_report(directory, result, events, totals)
        except (OSError, KeyError, TypeError, ValueError, RuntimeError, IndexError) as exc:
            result["edges"] = dict(status="indeterminate", issue=str(exc))
    return result


def analyze(directory: Path, *, edges=False) -> dict:
    """Return a JSON report, including an explicit error for unusable archives."""
    try:
        return audit(directory, edges=edges)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return dict(run=directory.name, transport_verified=False, commands=[], error=str(exc))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--edges", action="store_true", help="Compare key codes around acknowledged KSS edges")
    args = parser.parse_args()
    result = analyze(args.directory, edges=args.edges)
    print(json.dumps(result, allow_nan=False))
    if "error" in result:
        raise SystemExit(1)
