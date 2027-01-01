"""Compare closed P3853 boot directories offline, using the first as baseline.

Example: python3 -B lab/registration.py .local-mmi/linux/p/{A001,A003,A004}
Times are host monotonic seconds from status.started_us. Each pair brackets
one complete probe. Consecutive observations do not imply continuous service.
Untimed snapshots stay separate from the supervisor's sampling history.
Run identifiers describe probe endpoints only. The interval belongs to
the ARM boot and does not establish a continuous J285 attachment.
D5 observations use guest uptime in centiseconds. R counts new log lines,
not service readiness. A skipped deadline and loss of log bytes are distinct.

--startup adds D44 goal records, guest CPU pressure and host milestones.
Example: python3 -B lab/registration.py --startup --summary .local-mmi/linux/p/{A089,A087,A088}
--media includes --startup and joins D62M lifecycle records to the same S/R/D43G windows.
--goals checks the closed D44/D65 profiles and the four consecutive probes from D64.
--snapshot also allows a separate, file-only copy with its original status.json
and complete log lines. Never point it at a live ARM directory. A prefix is
not a completed observation. Do not subtract guest time from host time.
"""
import argparse
from collections import Counter
import hashlib
from itertools import groupby
import json
from pathlib import Path
import re


TUNERS = "/radio/tuners"
STATIONS = "/radio/stations"
SOURCES = "/entertainmentcontrol/sources"
PLAYERS = "/media/players"
DISPLAY = "/kombisync/mmidisplaystatuses"
REQUESTS = "/kombisync/kombidisplayrequests"

D5_COUNTS = ("reg", "unreg", "conn", "notify", "pub", "usb")
D5_RECORD = {
    "B": r"t0=\d+",
    "P": r"lo=(?:\d+|\?) hi=\d+ new=[0-9a-f]{4}",
    "S": (r"i=\d+ a=[MF] lo=\d+ hi=\d+ gap=\d+ n=[RSDZTtXxKWPI?]{7} kp=[RSDZTtXxKWPI?]{2}"
          r" b=(?:\d+|\?) f=(?:\d+|\?) tx=(?:\d+|\?) rx=(?:\d+|\?)"
          r" sm=(?:[0-4-]{2}[1-]|\?) be=(?:[0-9X-]{8}[1-]{2}|\?) cut=[01?]{2}"),
    "R": (r"i=\d+ t=\d+ trace=[01?] svc=[RU?] step=[0-3?] loss=[01?]"
          + "".join(rf" {k}=(?:\d+|\?)" for k in (*D5_COUNTS, "seq"))),
    "E": r"t=\d+ sent=\d+ skipped=\d+ reason=(?:done|clock|sleep)",
}
GOALS = ("goal.kombisync.early", "goal.tuner.source.UNIFIED", "goal.tuner.source.FM", "goal.tuner.context.general")
TRANSITIONS = ("start", "timeout_or_failure", "recovered", "gave_up", "reached")
STARTUP_RECORD = re.compile(r"D43G i=(0|[1-9]\d?) t=(\d{1,15}) events=(\?|-(?:[1-4][1-5]){0,20})"
                            r" psi=(\?|0|[1-9]\d{0,19})\r?\n", re.ASCII)
MEDIA_RECORD = re.compile(r"D62M i=(0|[1-9]\d?) t=(\d{1,15}) events=(\?|-(?:02|[1-9][1-4]){0,24})\r?\n", re.ASCII)
MEDIA_PHASES = ("before_start", "start_failed", "dependency_timeout", "dependencies_after_timeout")
# This observer uses a fixed codebook. A different image needs independent validation.
MEDIA_IMAGE_SHA256 = "0870e76ec0bffb30a0d0f1d38d74f24abcbf5e9995736dd745ea22ed01f286d3"
MEDIA_FILES = {"d5-boot": 7717, "d5-filter.awk": 4018, "d62.awk": 1250}
# A089, with only the local data root, temporary image directory and epoch normalized.
GOALS_COMMAND_SHA256 = "9026587fa64e7c6ce1bd54e9d9683f67883b9578be9b2503392b23da9543257b"
# Exact intersection in D43. Counting 28 unrelated paths is insufficient.
COMMON = frozenset(("/carglobal /charisma /chassis /display /displaysettings /displayspeed /distance "
                    "/drivingrange /drivingstate /hvac /lighting /maintenance /mcpdisplaymanager "
                    "/mcpinputmanager /mcppopupmanager /mirror /parking /rangecalculation "
                    "/samples/native/simpleservice /seating /time /tire /tripcomputer /unit "
                    "/vehicleinformation /vehiclesound /window /wiper").split())


def count(value):
    return value if type(value) is int and value >= 0 else None


def paths(row):
    registry = row.get("registry")
    if row.get("error") or not isinstance(registry, list):
        return None
    if all(isinstance(p, str) and p.startswith("/") for p in registry):
        return set(registry)
    return None


def response(check):
    code = check.get("status")
    return dict(status=code, items=count(check.get("items")) if code == 200 else None)


def resource(checks, key, registry):
    check = checks.get(key, {})
    registered = key.rpartition("/")[0] in registry if registry is not None else check.get("registered")
    return dict(registered=registered, **response(check))


def radio(checks, registered):
    """Require the catalog and a tuner in the same probe. No inference about audio."""
    stations = checks.get(STATIONS, {})
    tuner, station = response(checks.get(TUNERS, {})), response(stations)
    matches = selected = None
    if station["items"] is not None:
        # D3 already scored the catalog. bench.probe instead saved the FM subset.
        matches = count(stations.get("virtual_fm"))
        fm = stations.get("FM")
        if isinstance(fm, list) and len(fm) <= station["items"] and all(isinstance(s, dict) for s in fm):
            matches = sum(any(s.get("name") == f"Rai Radio {n}" and s.get("frequencyKhz") == 90000 + 1000 * n
                              for s in fm) for n in (1, 2, 3))
            selected = [s.get("frequencyKhz") for s in fm if s.get("isSelected") is True]
    usable = None
    if (registered is False or stations.get("usable") is False or matches not in (None, 3)
            or tuner["items"] == 0 or (station["items"] is not None and station["items"] < 3)
            or any(r["status"] not in (None, 200) for r in (tuner, station))):
        usable = False
    elif registered is True and tuner["items"] and matches == 3:
        usable = True
    return dict(registered=registered, tuners=tuner, stations=station, virtual_fm=matches,
                selected_fm_khz=selected, usable=usable)


def seconds(stamp, status):
    if stamp is None:
        return None
    if count(stamp) is None or not status["started_us"] <= stamp <= status["host_us"]:
        raise ValueError(f"{status['boot']}: timestamp outside closed boot")
    return (stamp - status["started_us"]) / 1_000_000


def interval(row, status):
    start, end = row.get("start_us"), row.get("end_us", row.get("host_us"))
    if start is None or end is None:
        return None
    bounds = [seconds(start, status), seconds(end, status)]
    if bounds[0] > bounds[1]:
        raise ValueError(f"{status['boot']}: reversed sample interval")
    return bounds


def windows(samples, key):
    result = []
    for value, group in groupby(samples, key=lambda s: s[key]):
        run = list(group)
        result.append(dict(value=value, samples=len(run), first_s=run[0]["time"], last_s=run[-1]["time"]))
    return result


def history(rows, status):
    """Keep acquisition gaps distinct from path withdrawals between valid lists."""
    samples, losses, errors = [], [], Counter()
    previous = previous_time = None
    for row in rows:
        when = interval(row, status)
        if when is None or (samples and when[0] < samples[-1]["time"][1]):
            raise ValueError(f"{status['boot']}: missing or unordered services.jsonl timestamps")
        registry = paths(row)
        checks = row.get("checks", {})
        sample = dict(time=when, registry="unobserved", services=None,
                      radio=None, sources=None, players=None, kombisync=None)
        if registry is None:
            errors[row.get("error", "missing_registry")] += 1
        else:
            if previous is not None and previous - registry:
                losses.append(dict(before_s=previous_time, after_s=when, removed=sorted(previous - registry)))
            previous, previous_time = registry, when
            sample.update(registry="observed", services=len(registry),
                          radio=radio(checks, "/radio" in registry),
                          sources=resource(checks, SOURCES, registry),
                          players=resource(checks, PLAYERS, registry),
                          kombisync=dict(ready=row.get("ready"), **resource(checks, DISPLAY, registry)))
        samples.append(sample)
    sizes = [s["services"] for s in samples if s["services"] is not None]
    metrics = ("registry", "services", "radio", "sources", "players", "kombisync")
    return dict(samples=len(rows), registry_reads=len(sizes), peak_services=max(sizes, default=None),
                last_observed_services=sizes[-1] if sizes else None,
                errors=errors, registry_losses=losses if len(sizes) >= 2 else None,
                windows={key: windows(samples, key) for key in metrics})


def manual(row):
    """Early manual readings used monotonic seconds and retained no FM identities."""
    checks = {}
    sample = dict(start_us=round(row["start"] * 1_000_000), end_us=round(row["end"] * 1_000_000),
                  checks=checks)
    for reading in row["readings"]:
        key, code = reading["resource"], reading["st"]
        if key == "/registry/" and code == 200:
            sample["registry"] = reading["result"]
        elif key in (DISPLAY, STATIONS, TUNERS, PLAYERS, SOURCES):
            checks[key] = dict(status=code, items=count(reading.get("result")))
    return sample


def probe_time(name, row, status):
    """Read flat historical timestamps or a complete nested observation."""
    meta = row.get("observation", row)
    if "observation" in row:
        fields = ("boot", "birth", "start_us", "end_us", "elapsed_us", "clock", "run_begin", "run_end")
        if not isinstance(meta, dict) or not all(k in meta for k in fields):
            raise ValueError(f"{name}: incomplete observation")
        if any(k in row and (type(row[k]) is not type(meta[k]) or row[k] != meta[k]) for k in fields):
            raise ValueError(f"{name}: conflicting observation metadata")
        for source in (row, meta):
            if "host_us" in source and count(source["host_us"]) != meta["end_us"]:
                raise ValueError(f"{name}: conflicting observation end")
    birth = meta.get("birth")
    if (meta.get("boot", status["boot"]) != status["boot"]
            or ("birth" in meta and (type(birth) not in (int, float) or not 0 < birth < float("inf")
                                     or birth != status.get("birth")))):
        raise ValueError(f"{name}: mismatched boot identity")
    result = dict(interval_s=interval(meta, status), boot_id_recorded="boot" in meta)
    if "observation" in row:
        if (meta["clock"] != "CLOCK_MONOTONIC" or result["interval_s"] is None
                or count(meta["elapsed_us"]) != meta["start_us"] - status["started_us"]):
            raise ValueError(f"{name}: inconsistent observation clock")
        begin, end = meta["run_begin"], meta["run_end"]
        if any(v is not None and (not isinstance(v, str) or not re.fullmatch(r"L[0-9]{3,5}", v))
               for v in (begin, end)):
            raise ValueError(f"{name}: invalid observation run identifier")
        result.update(run_begin=begin, run_end=end, run_endpoints_differ=begin != end)
    return result


def snapshot(name, row, status):
    timing = probe_time(name, row, status)
    checks = row.get("checks", {})
    sources, players = checks.get(SOURCES, {}), checks.get(PLAYERS, {})
    registry = paths(row)
    registered = "/radio" in registry if registry is not None else None
    size = len(registry) if registry is not None else None
    detail = row.get("registry")
    if isinstance(detail, dict) and detail.get("status") == 200:
        size = count(detail.get("items"))
        registered = checks.get(STATIONS, {}).get("registered")
        if checks.get(TUNERS, {}).get("registered") != registered:
            registered = None
    result = dict(file=name, **timing, utc=row.get("utc"), services=size, radio=radio(checks, registered),
                  sources=resource(checks, SOURCES, registry), players=resource(checks, PLAYERS, registry),
                  kombisync=resource(checks, DISPLAY, registry))
    if "summary" in row:
        groups = checks.get("/entertainmentcontrol/groups", {})
        result.update(usb_ready=sources.get("usb_ready"), main_active=sources.get("main_active"),
                      main_group_resolved=groups.get("main_group_resolved"), main_group_usable=groups.get("usable"),
                      usb_player_usable=players.get("usable"), usb_entries=players.get("usb_entries"),
                      usb_browser_usable=checks.get("/media/browsers", {}).get("usable"),
                      display_ready=row["summary"].get("display_ready"),
                      tested=row["summary"].get("tested"), usable=row["summary"].get("usable"))
    if REQUESTS in checks:
        result["display_request_error"] = checks[REQUESTS].get("error")
    return result


def configuration(boot, overlay, rows):
    command = boot.get("command", [])
    hashes = boot.get("sha256", {})

    def option(flag):
        return command[command.index(flag) + 1] if flag in command else None

    args = dict(arg.split("=", 1) for arg in (option("-append") or "").split() if "=" in arg)
    runtime_dir = Path(command[0]).parent.name if command else None
    runtime = boot.get("runtime", "original" if runtime_dir == "qemu-arm" else None)
    initrd = Path(option("-initrd") or "").name
    if overlay and initrd in hashes and overlay.get("sha256") != hashes[initrd]:
        raise ValueError(f"{boot['boot']}: overlay differs from boot.json")
    base = hashes.get(initrd) if initrd == "radio.cpio" else overlay.get("source_sha256")
    probes = [row["checks"] for row in rows if row.get("checks")]
    return dict(git=boot.get("git"), runtime=runtime, runtime_dir=runtime_dir,
                machine=option("-machine"), cpu=option("-cpu"),
                smp=option("-smp"), memory_mib=option("-m"), rdinit=args.get("rdinit"),
                profile=args.get("mmi_profile"), mode=args.get("mmi_mode"), trace=args.get("d5_trace"),
                qemu_sha256=hashes.get("qemu-system-aarch64"), supervisor_sha256=hashes.get("arm.py"),
                kernel_sha256=hashes.get("linux-jammy"), usb_sha256=hashes.get("media.img"),
                initrd=initrd or None, initrd_sha256=hashes.get(initrd), base_sha256=base,
                observer_bytes=overlay.get("files", {}).get("d5-boot"),
                display_requests_observed=any(REQUESTS in checks for checks in probes) if probes else None)


def log_markers(text):
    return dict(usb_wav_verified="USB WAV verified on read-only" in text,
                observer_dev_null_error=bool(re.search(r"/d5-boot:.*can't open '/dev/null'", text)),
                observer_started="D5v1 B " in text,
                observer_done=bool(re.search(r"D5v1 E .*reason=done", text)))


def d5_report(text, requested, *, allow_prefix=False):
    """Pair complete S/R records only. Never count the overlapping be window or seq as events."""
    records = []
    for line, raw in enumerate(text.splitlines(keepends=True), 1):
        if "D5v1 " not in raw:
            continue
        prefix, _, fields = raw.rstrip("\r\n").partition(" ")
        kind, _, fields = fields.partition(" ")
        if (prefix != "D5v1" or not raw.endswith("\n") or len(raw) > 258 or kind not in D5_RECORD
                or not re.fullmatch(D5_RECORD[kind], fields, re.ASCII)):
            return dict(status="invalid_record", line=line)
        records.append((kind, line, dict(token.split("=") for token in fields.split())))
    if not records:
        return dict(status="absent")
    prefix_only = records[-1][0] != "E"
    if records[0][0] != "B" or (prefix_only and not allow_prefix):
        return dict(status="incomplete")
    begin, end = records[0][2], records[-1][2]
    has_radio = any(kind == "R" for kind, _, _ in records)
    last = int(begin["t0"])
    samples, paths = [], []
    anchor = trace = pending = cursor_index = None
    skipped = 0
    body = records[1:] if prefix_only else records[1:-1]
    for kind, line, item in body:
        if pending is not None and kind != "R":
            return dict(status="missing_radio_pair", line=pending["line"])
        if kind == "P":
            hi = int(item["hi"])
            if hi < last or (item["lo"] != "?" and not int(begin["t0"]) <= int(item["lo"]) <= hi):
                return dict(status="invalid_path_time", line=line)
            paths.append(dict(line=line, lo_cs=None if item["lo"] == "?" else int(item["lo"]),
                              hi_cs=hi, new=item["new"]))
            last = hi
        elif kind == "S":
            anchor = anchor or item["a"]
            i, lo, hi, gap = (int(item[k]) for k in ("i", "lo", "hi", "gap"))
            skipped += gap
            if i != len(samples) + skipped or i > 15 or not last <= lo <= hi or item["a"] != anchor:
                return dict(status="invalid_sample", line=line)
            last = hi
            sample = dict(i=i, line=line, lo_cs=lo, hi_cs=hi, gap=gap, cut=item["cut"],
                          sm=item["sm"], be=item["be"])
            samples.append(sample)
            if has_radio:
                pending = sample
        elif kind == "R" and pending is not None:
            trace = trace or item["trace"]
            if int(item["i"]) != pending["i"] or int(item["t"]) != last or item["trace"] != trace:
                return dict(status="invalid_radio_pair", line=line)
            counts = {k: None if item[k] == "?" else int(item[k]) for k in (*D5_COUNTS, "seq")}
            unknown = ("?" in (item["step"], item["loss"], trace, pending["be"], pending["cut"][1])
                       or None in counts.values())
            issue = "unknown" if unknown else "loss" if item["loss"] == "1" else None
            # A failed backend read leaves the guest cursor at its previous position.
            # A loss resets it, so the next successful read starts at this index.
            pending.update(radio_line=line, svc=item["svc"], step=item["step"], loss=item["loss"],
                           observed=counts, excluded=issue, previous_read=cursor_index)
            if not unknown:
                cursor_index = pending["i"]
            pending = None
        else:
            return dict(status="unexpected_record", line=line)
    if pending is not None:
        return dict(status="missing_radio_pair", line=pending["line"])
    if not prefix_only and (int(end["t"]) < last or len(samples) != int(end["sent"])
                            or skipped != int(end["skipped"]) or end["reason"] != "done"
                            or len(samples) + skipped != (16 if has_radio else 12)):
        return dict(status="incomplete", reason=end["reason"])
    if trace in ("0", "1") and (trace == "1") != (requested == "1"):
        return dict(status="trace_mismatch")
    state = "observed" if has_radio else "legacy_no_radio_records"
    result = dict(status="prefix" if prefix_only else state, trace=trace, anchor=anchor,
                  t0_cs=int(begin["t0"]), end_cs=None if prefix_only else int(end["t"]),
                  skipped=skipped, paths=paths, samples=samples)
    if has_radio:
        valid = [s for s in samples if not s["excluded"]]
        result.update(valid_indices=[s["i"] for s in valid],
                      excluded=dict(Counter(s["excluded"] for s in samples if s["excluded"])),
                      backend_cut=[s["i"] for s in valid if s["cut"][1] == "1"],
                      published_with_svc_u=[s["i"] for s in valid if s["svc"] == "U" and s["observed"]["pub"]],
                      counts=d5_counts(valid, trace),
                      limits="Guest uptime dates observations. reg counts attempts. seq can repeat per connection. "
                             "loss=0 cannot exclude discarded long lines. No RUDI or playback credit.")
    return result


def d5_counts(samples, trace):
    """Trace-off observations can still contain direct RadioLab and MediaLab stderr."""
    return {k: sum(s["observed"][k] for s in samples)
            if samples and (trace == "1" or k in ("notify", "pub", "usb")) else None for k in D5_COUNTS}


def compare_d5(first, second, *, allow_prefix=False):
    """Compare deltas with the same scheduled endpoints, trace setting and time anchor."""
    accepted = {"observed", "prefix"} if allow_prefix else {"observed"}
    if (first.get("status") not in accepted or second.get("status") not in accepted
            or first.get("trace") is None or second.get("trace") is None
            or first["trace"] != second["trace"] or first["anchor"] != second["anchor"]):
        return None
    windows = [{(s["i"], s["previous_read"]): s for s in report["samples"] if not s["excluded"]}
               for report in (first, second)]
    common = sorted(windows[0].keys() & windows[1].keys())
    if not common:
        return None
    counts = [d5_counts([window[key] for key in common], first["trace"]) for window in windows]
    return dict(indices=[i for i, _ in common], counts={k: [r[k] for r in counts] for k in D5_COUNTS})


def startup_profile(boot, overlay, config):
    """Match the selected observer to the recorded command and temporary copy."""
    cmd = boot.get("command", [])
    args = cmd[cmd.index("-append") + 1].split() if "-append" in cmd else []
    if not any(a.startswith("d5_startup=") for a in args) and not overlay.get("trace_startup"):
        return "not_requested"
    flags = {"d5_startup": "1", "d5_trace": "1", "rdinit": "/d5-boot",
             "mmi_mode": "MMI-Paired", "mmi_profile": "usb"}
    if (cmd.count("-append") != 1 or cmd.count("-initrd") != 1 or overlay.get("trace_startup") is not True
            or not re.fullmatch(r"[a-f0-9]{64}", config["initrd_sha256"] or "")
            or overlay.get("sha256") != config["initrd_sha256"]
            or any([a for a in args if a.startswith(key + "=")] != [f"{key}={value}"]
                   for key, value in flags.items())):
        return "profile_mismatch"
    return "requested"


def startup_guest(log, d5, profile):
    """Join each D43G to its own S/R pair; only adjacent intact intervals can bridge events."""
    lines = {n: raw for n, raw in enumerate(log.splitlines(keepends=True), 1) if "D43G" in raw}
    if profile != "requested":
        return dict(status="unexpected_records" if lines and profile == "not_requested" else profile)
    if d5["status"] not in ("observed", "prefix") or d5.get("trace") != "1":
        return dict(status="unconfirmed_d5", d5_status=d5["status"])
    if not lines:
        return dict(status="missing_records")
    expected = {s["radio_line"] + 1 for s in d5["samples"]}
    if lines.keys() != expected:
        return dict(status="misplaced_records", missing=sorted(expected - lines.keys()),
                    extra=sorted(lines.keys() - expected))

    samples, resolutions, failures = [], [], {}
    controlled = False
    pressure_us = elapsed_us = 0
    for s in d5["samples"]:
        n, index, stamp = s["radio_line"] + 1, s["i"], s["hi_cs"]
        match = STARTUP_RECORD.fullmatch(lines[n])
        if (not match or s["line"] + 2 != n or int(match[1]) != index or int(match[2]) != stamp):
            return dict(status="invalid_pair", line=n)
        events = match[3]
        codes = [events[j:j+2] for j in range(1, len(events), 2)]
        psi = None if match[4] == "?" else int(match[4])
        if (psi is not None and psi >= 1 << 64) or len(codes) != len(set(codes)):
            return dict(status="invalid_payload", line=n)
        issue = s["excluded"]
        if not issue and s["gap"]:
            issue = "skipped"
        if not issue and index and s["previous_read"] != index - 1:
            issue = "cursor_gap"
        if not issue and events == "?":
            issue = "unknown_events"
        row = dict(i=index, line=n, uptime_cs=stamp, excluded=issue, events=[], psi_total_us=psi,
                   pressure=None, pressure_issue=None)
        prev = samples[-1] if samples else None
        samples.append(row)
        if issue:
            failures.clear()
            row["pressure_issue"] = "excluded"
            continue

        for code in codes:
            goal = GOALS[int(code[0]) - 1]
            phase = TRANSITIONS[int(code[1]) - 1]
            row["events"].append(dict(goal=goal, event=phase))
            controlled |= code == "11"
            if not controlled:
                continue
            if phase == "timeout_or_failure":
                failures[goal] = index if goal not in failures else None
            else:
                prior = failures.pop(goal, None)
                if prior is not None and phase in ("recovered", "gave_up"):
                    resolutions.append(dict(goal=goal, first_i=prior, last_i=index, outcome=phase))

        if not prev or prev["excluded"] or prev["i"] + 1 != index:
            row["pressure_issue"] = "no_adjacent_sample"
        elif psi is None or prev["psi_total_us"] is None:
            row["pressure_issue"] = "unknown_counter"
        else:
            duration = (stamp - prev["uptime_cs"]) * 10_000
            delta = psi - prev["psi_total_us"]
            if duration <= 0 or not 0 <= delta <= duration:
                row["pressure_issue"] = "inconsistent_delta"
            else:
                elapsed_us += duration
                pressure_us += delta
                row["pressure"] = dict(elapsed_us=duration, some_us=delta, ratio=delta / duration)
    excluded = Counter(s["excluded"] for s in samples if s["excluded"])
    state = "partial" if excluded or d5["status"] == "prefix" else "observed"
    return dict(status=state if controlled else "no_control", kombisync_start_seen=controlled, anchor=d5["anchor"],
                samples=samples, excluded=dict(excluded), resolutions=resolutions if controlled else None,
                pressure=dict(elapsed_us=elapsed_us, some_us=pressure_us if elapsed_us else None,
                              ratio=pressure_us / elapsed_us if elapsed_us else None))


def startup_host(rows, status):
    """Report observed probe windows, not the instant the service became usable."""
    first = {}
    previous_catalog_end = None
    for row in rows:
        registry = paths(row) or set()
        checks = row.get("checks", {})
        stations = radio(checks, "/radio" in registry)
        players = resource(checks, PLAYERS, registry)
        sources = resource(checks, SOURCES, registry)
        fm = checks.get(STATIONS, {}).get("FM")
        when = interval(row, status)
        catalog = (when[1] > when[0] and stations["usable"] is True and stations["tuners"]["items"] == 3
                   and stations["stations"]["items"] == 5 and isinstance(fm, list) and 3 <= len(fm) <= 5
                   and all(isinstance(s, dict) for s in fm)
                   and all(sum(s.get("name") == f"Rai Radio {n}" and s.get("frequencyKhz") == 90000 + n * 1000
                               for s in fm) == 1 for n in (1, 2, 3)))
        for key, observed in (
                ("registry", bool(registry)), ("common_28", COMMON <= registry),
                ("sources", sources["registered"] and sources["items"]),
                ("players", players["registered"] and (players["items"] or 0) >= 2),
                ("speech", "/speech" in registry), ("radio", "/radio" in registry),
                ("catalog", catalog), ("second_catalog", catalog and previous_catalog_end is not None
                                       and when[0] >= previous_catalog_end)):
            if observed and key not in first:
                first[key] = when
        previous_catalog_end = when[1] if catalog else None
    return first


def startup_cpu(stream, status):
    """Integrate complete host QEMU intervals until +60 s, with no interpolation."""
    origin = status["started_us"]
    initial = last = birth = deadline = None
    cpu = wait = 0
    for n, raw in enumerate(stream):
        row = json.loads(raw)
        t = count(row.get("host_us"))
        if t is None:
            return dict(status="invalid_clock")
        if n == 0:
            if row.get("event") != "start" or t > origin:
                return dict(status="missing_start")
            deadline = t
            continue
        if t > origin + 60_000_000 or row.get("event") == "close":
            break
        processes = row.get("processes")
        deadline += 1_000_000
        if (row.get("event") != "sample" or row.get("missed") != 0 or not origin <= t <= status["host_us"]
                or not isinstance(processes, list) or len(processes) != 1
                or count(row.get("deadline_us")) != deadline or not 0 <= t - deadline < 1_000_000):
            return dict(status="incomplete")
        proc = processes[0]
        if (proc.get("exe") != "qemu-system-aarch64" or count(proc.get("pid")) is None
                or proc["pid"] != status.get("pid") or count(proc.get("start_ticks")) is None
                or (birth is not None and birth != proc["start_ticks"])):
            return dict(status="process_mismatch")
        if last is None:
            initial = last = t
            birth = proc["start_ticks"]
            continue
        pct = proc.get("cpu_pct")
        if (not 0 < t - last <= 2_000_000 or type(pct) not in (int, float)
                or not 0 <= pct < float("inf") or count(proc.get("wait_ns")) is None):
            return dict(status="invalid_interval")
        cpu += pct * (t - last) / 100_000_000
        wait += proc["wait_ns"]
        last = t
    if initial is None or status["host_us"] - origin < 60_000_000 or last - origin < 59_000_000:
        return dict(status="incomplete")
    return dict(status="observed", interval_s=[seconds(initial, status), seconds(last, status)],
                cpu_s=round(cpu, 6), wait_ms=round(wait / 1e6, 6))


def compare_startup(first, second):
    """Compare PSI only on intact pairs with the same guest schedule and anchor."""
    stats = (first, second)
    keys = first["host_probes_s"].keys() | second["host_probes_s"].keys()
    a, b = first["guest"], second["guest"]
    matched = None
    if a.get("anchor") and a["anchor"] == b.get("anchor"):
        pairs = [{s["i"]: s["pressure"] for s in r["samples"] if s["pressure"]} for r in (a, b)]
        matched = [dict(indices=[i - 1, i], pressure=[p[i] for p in pairs])
                   for i in sorted(pairs[0].keys() & pairs[1].keys())]
    return dict(host_probes_s={k: [r["host_probes_s"].get(k) for r in stats] for k in sorted(keys)},
                host_cpu=[r["host_cpu"] for r in stats], guest_status=[r["guest"]["status"] for r in stats],
                guest_pressure=matched)


def media_host(rows, status):
    """Keep resource responses separate from the two root registrations in each probe."""
    first, samples = {}, []
    for row in rows:
        when = interval(row, status)
        registry = paths(row)
        state = None
        if registry is not None:
            player = response(row.get("checks", {}).get(PLAYERS, {}))
            state = dict(media="/media" in registry, filebrowser="/filebrowser" in registry,
                         status=count(player["status"]), items=player["items"])
            for key in ("media", "filebrowser"):
                if state[key]:
                    first.setdefault(key, when)
            if state["media"] and (state["items"] or 0) >= 2:
                first.setdefault("two_players", when)
        samples.append(dict(time=when, state=state))
    return dict(first_s=first, windows=windows(samples, "state"))


def media_profile(boot, status, manifest, config, startup, observer):
    command = boot.get("command", [])
    args = command[command.index("-append") + 1].split() if "-append" in command else []
    flags = [a for a in args if a.startswith("d62_media=")]
    markers = [record.get("trace_media") for record in (boot, status, manifest)]
    files = manifest.get("files", {})
    if not flags and not any(markers) and "d62.awk" not in files and config["initrd_sha256"] != MEDIA_IMAGE_SHA256:
        return "not_requested"
    if (startup["profile"] != "requested" or flags != ["d62_media=1"]
            or any(value is not True for value in markers)
            or manifest.get("trace_pcm") or any(a.startswith("d5_pcm=") for a in args)
            or config["initrd"] != "radio-d5.cpio" or config["initrd_sha256"] != MEDIA_IMAGE_SHA256
            or manifest.get("expected_config_sha256") != observer.MEDIA_CONFIG_SHA256
            or manifest.get("source_sha256") != observer.BASE_SHA256
            or manifest.get("segments") != 8 or manifest.get("size") != observer.BASE_SIZE + 13_480
            or files != MEDIA_FILES):
        return "profile_mismatch"
    return "requested"


def media_guest(log, d5, startup, profile, services):
    """Use only the fresh part of a complete, adjacent D5 window. Never recover event text."""
    lines = {n: raw for n, raw in enumerate(log.splitlines(keepends=True), 1) if "D62M" in raw}
    if profile != "requested":
        return dict(status="unexpected_records" if lines and profile == "not_requested" else profile)
    if not startup.get("samples"):
        return dict(status="unconfirmed_startup", startup_status=startup["status"])
    if not lines:
        return dict(status="missing_records")
    expected = {s["line"] + 1 for s in startup["samples"]}
    if lines.keys() != expected:
        return dict(status="misplaced_records", missing=sorted(expected - lines.keys()),
                    extra=sorted(lines.keys() - expected))

    samples, previous_lo = [], None
    positive = {"media": False, "filebrowser": False}
    for s, goal in zip(d5["samples"], startup["samples"], strict=True):
        n = goal["line"] + 1
        match = MEDIA_RECORD.fullmatch(lines[n])
        if not match or int(match[1]) != s["i"] or int(match[2]) != s["hi_cs"]:
            return dict(status="invalid_pair", line=n)
        payload = match[3]
        codes = [payload[j:j+2] for j in range(1, len(payload), 2)]
        if len(set(codes)) != len(codes) or (payload != "?" and (s["gap"] or s["excluded"])):
            return dict(status="invalid_payload", line=n)
        # A duplicate D43G goal has its own exclusion. Only shared read failures
        # affect both parsers. D62M also rejects overlong lines and duplicates.
        issue = goal["excluded"] if goal["excluded"] != "unknown_events" else None
        if not issue and payload == "?":
            issue = "unknown_events"
        row = dict(i=s["i"], line=n, uptime_cs=s["hi_cs"], excluded=issue,
                   window_cs=None, events=[], usb_ready=None)
        samples.append(row)
        lower = previous_lo
        previous_lo = s["lo_cs"]
        if issue:
            continue
        row.update(window_cs=[lower, s["hi_cs"]], usb_ready=s["observed"]["usb"])
        for code in codes:
            if code == "02":
                service, event = "MediaLab", "usb_failed"
            else:
                number = int(code[0])
                service, event = services[number - 1], MEDIA_PHASES[int(code[1]) - 1]
                positive["filebrowser" if 4 <= number <= 8 else "media"] = True
            row["events"].append(dict(code=code, service=service, event=event))

    excluded = Counter(s["excluded"] for s in samples if s["excluded"])
    state = "partial" if excluded or d5["status"] == "prefix" or not all(positive.values()) else "observed"
    return dict(status=state if any(positive.values()) else "no_lifecycle_control",
                service_markers_seen=positive, valid_indices=[s["i"] for s in samples if not s["excluded"]],
                anchor=d5["anchor"], excluded=dict(excluded), samples=samples)


def goals_profile(boot, status, manifest, config, startup, observer):
    """Recognize only the two measured images, without shelling out to the launcher."""
    command = boot.get("command", [])
    if (startup["profile"] != "requested" or len(command) != 49 or not all(isinstance(s, str) for s in command)
            or not re.fullmatch(r"/dev/shm/a3-arm-[A-Za-z0-9_-]+/radio-d5\.cpio", command[46])
            or not re.search(r"\bmmi_epoch=[1-9][0-9]*\b", command[-1])
            or boot.get("runtime") != "linux" or status.get("runtime") != "linux"
            or any("trace_media" in record or "trace_pcm" in record for record in (boot, status, manifest))
            or any(not re.fullmatch(r"[a-f0-9]{64}", config[key] or "") for key in
                   ("qemu_sha256", "kernel_sha256", "usb_sha256", "supervisor_sha256"))):
        return "profile_mismatch"
    binary = Path(command[0])
    if not binary.is_absolute() or len(binary.parents) < 4 or binary.parents[3].name != ".local-mmi":
        return "profile_mismatch"
    normalized = [arg.replace(str(binary.parents[3]), "<local>") for arg in command]
    normalized[46] = "<private>/radio-d5.cpio"
    normalized[-1] = re.sub(r"\bmmi_epoch=[0-9]+\b", "mmi_epoch=0", normalized[-1])
    if hashlib.sha256("\0".join(normalized).encode()).hexdigest() != GOALS_COMMAND_SHA256:
        return "profile_mismatch"
    expected = dict(source_sha256=observer.BASE_SHA256, sha256=observer.D44_SHA256,
                    size=observer.BASE_SIZE + 11_664, segments=8, trace_startup=True,
                    files={"d5-boot": 7381, "d5-filter.awk": 3909})
    if all("parallel_goals" not in r for r in (boot, status, manifest)) and manifest == expected:
        return "D44"
    expected.update(parallel_goals=16, reference_sha256=observer.D44_SHA256, sha256=observer.D65_SHA256,
                    effective_base_sha256=observer.D65_BASE_SHA256, init_sha256=observer.D65_INIT_SHA256,
                    delta_offset=observer.D65_OFFSET)
    if manifest == expected and all(count(r.get("parallel_goals")) == 16 for r in (boot, status, manifest)):
        return "D65"
    return "profile_mismatch"


def goals_probes(rows, status):
    """Anchor K to the first two consecutive KombiSync confirmations. Never skip a failed probe."""
    samples, anchor, previous_pair = [], None, False
    earliest_next = 0
    ready_before = False
    first_pair = None
    for line, row in enumerate(rows, 1):
        registry, checks = paths(row), row.get("checks", {})
        display = response(checks.get(DISPLAY, {}))
        ready = bool(registry and "/kombisync" in registry and display["items"] is not None)
        if row.get("ready") is not ready:
            return dict(status="inconsistent_ready", line=line)
        confirmed = ready and ready_before
        if confirmed and anchor is None:
            if status.get("first_ready_us") != row.get("host_us"):
                return dict(status="anchor_mismatch")
            anchor = line
        ready_before = ready
        if anchor is None:
            continue
        when = interval(row, status)
        observations = [response(checks.get(key, {})) for key in (SOURCES, PLAYERS, TUNERS, STATIONS)]
        valid = ready and row["start_us"] >= earliest_next and when[0] < when[1] and all(
            count(item["status"]) in range(100, 600) and (item["status"] != 200 or item["items"] is not None)
            for item in observations)
        earliest_next = row["host_us"] + (15_000_000 if confirmed else 6_000_000)
        paths_seen = registry or set()
        players = resource(checks, PLAYERS, paths_seen)
        fm = radio(checks, "/radio" in paths_seen)
        stations = checks.get(STATIONS, {}).get("FM")
        pair = (valid and players["registered"] and (players["items"] or 0) >= 2
                and "/filebrowser" in paths_seen and fm["usable"] is True and fm["tuners"]["items"] == 3
                and isinstance(stations, list) and 3 <= len(stations) <= fm["stations"]["items"]
                and all(isinstance(item, dict) for item in stations)
                and all(sum(item.get("name") == f"Rai Radio {n}" and item.get("frequencyKhz") == 90000 + n * 1000
                            for item in stations) == 1 for n in (1, 2, 3)))
        if pair and previous_pair and first_pair is None:
            first_pair = dict(lines=[line-1, line], confirmed_s=when)
        previous_pair = pair
        if line <= anchor + 3:
            samples.append(dict(line=line, interval_s=when, valid=valid, players=players if valid else None,
                                filebrowser="/filebrowser" in paths_seen if valid else None,
                                sources=resource(checks, SOURCES, paths_seen) if valid else None,
                                radio=fm if valid else None, combined=pair if valid else None))
    if anchor is None:
        return dict(status="anchor_mismatch" if "first_ready_us" in status else "not_observed")
    complete = (len(samples) == 4 and all(s["valid"] for s in samples)
                and status.get("checked_us") == rows[-1].get("host_us"))
    return dict(status="observed" if complete else "partial", anchor_line=anchor,
                samples=samples, first_combined_pair=first_pair)


def analyze(directory: Path, *, startup=False, media=False, goals=False, allow_snapshot=False) -> dict:
    if goals and allow_snapshot:
        raise ValueError("The goal concurrency comparison requires closed ARM boots")
    media = media or goals
    startup = startup or media
    if startup:
        if __package__:
            from .retention import check_regular, reader, stamp
        else:
            from retention import check_regular, reader, stamp

    def contents(path):
        if not startup:
            return path.read_bytes()
        with reader(path) as stream:
            return stream.read()

    def file_stamps():
        files = {}
        for path in directory.iterdir():
            info = path.lstat()
            check_regular(info, path)
            files[path.name] = stamp(info)
        return files

    status = json.loads(contents(directory / "status.json"))
    copied = status.get("phase") != "closed"
    if (not re.fullmatch(r"A\d{3,5}", directory.name) or status.get("boot") != directory.name
            or (copied and not (startup and allow_snapshot and status.get("phase") in ("waiting", "available")))):
        raise ValueError(f"{directory.name}: expected a matching, closed ARM boot")
    if copied:
        live_root = Path(__file__).resolve().parents[1] / ".local-mmi/linux/p"
        if directory.resolve().is_relative_to(live_root.resolve()):
            raise ValueError("Snapshots must be separate file copies outside the ARM runtime tree")
        before = file_stamps()
        if status != json.loads(contents(directory / "status.json")):
            raise ValueError("Snapshot changed during read")
    if (any(count(status.get(k)) is None for k in ("started_us", "host_us"))
            or status["started_us"] > status["host_us"]):
        raise ValueError(f"{directory.name}: invalid boot interval")
    missing = []

    def read(name):
        path = directory / name
        data = contents(path).decode("utf-8") if path.is_file() else ""
        if not data.strip():
            missing.append(name)
        return data if name == "mmi.log" else data.strip()

    boot = json.loads(read("boot.json") or "{}")
    # boot.json predates the guest launch. Only status.started_us is the probe origin.
    recorded = count(boot.get("started_us", 0))
    if (recorded is None or recorded > status["started_us"]
            or any(boot[k] != status[k] for k in ("boot", "supervisor", "runtime", "birth")
                   if k in boot and k in status)):
        raise ValueError(f"{directory.name}: boot.json differs from status.json")
    overlay_path = directory / "overlay.json"
    overlay = json.loads(contents(overlay_path)) if overlay_path.is_file() else {}
    log = read("mmi.log")
    try:
        rows = [json.loads(line) for line in read("services.jsonl").splitlines() if line.strip()]
        series = history(rows, status)
    except ValueError as error:
        # A broken clock or a partial line must never join two apparent runs.
        missing.append(f"services.jsonl discarded: {error}")
        rows, series = [], history([], status)
    if series["registry_reads"] < 2:
        missing.append("registry history")
    if rows and status.get("checked_us") != rows[-1].get("host_us"):
        missing.append("history through final supervisor check")

    observations = []
    candidates = [(f"services.jsonl:{n}", paths(row)) for n, row in enumerate(rows, 1)]
    details = sorted(directory.glob("services-detail*.json"))
    if not details:
        missing.append("services-detail*.json")
    for path in [*sorted(directory.glob("manual-*.json")), *directory.glob("probe-isolated.json"), *details]:
        row = json.loads(contents(path))
        if path.name.startswith("manual-"):
            row = manual(row)
        point = snapshot(path.name, row, status)
        if point["interval_s"] is None:
            missing.append(f"{path.name} monotonic interval")
        observations.append(point)
        candidates.append((path.name, paths(row)))
    observations.sort(key=lambda point: point["interval_s"] or [float("inf")])
    # Compare one actual list per boot. A detailed D3 count has no path list.
    peak = max(((name, registry) for name, registry in candidates if registry is not None),
               key=lambda item: len(item[1]), default=None)
    largest = dict(source=peak[0], services=len(peak[1]), paths=sorted(peak[1])) if peak else None
    config = configuration(boot, overlay, rows)
    d5 = d5_report(log, config["trace"], allow_prefix=copied)
    report = dict(boot=directory.name, utc=boot.get("utc"),
                  closed_s=None if copied else seconds(status["host_us"], status),
                  first_kombisync_confirmed_s=seconds(status.get("first_ready_us"), status),
                  supervisor_last_count=status.get("services"), config=config, d5=d5,
                  log_markers=log_markers(log) if log else None, history=series, snapshots=observations,
                  largest_registry=largest, missing=missing)
    if startup:
        cpu = dict(status="missing")
        resource_log = directory / "resources.jsonl"
        if resource_log.is_file():
            with reader(resource_log) as stream:
                cpu = startup_cpu(stream, status)
        profile = startup_profile(boot, overlay, config)
        report["startup"] = dict(scope="snapshot" if copied else "closed", profile=profile,
                                 host_probes_s=startup_host(rows, status), host_cpu=cpu,
                                 guest=startup_guest(log, d5, profile),
                                 limits="Probe times are host intervals. Guest uptime marks sample ends only. "
                                        "CPU pressure covers the guest. No cross-clock latency or causal attribution.")
        if media:
            if __package__:
                from . import overlay as observer
            else:
                import overlay as observer
            profile = media_profile(boot, status, overlay, config, report["startup"], observer)
            guest = media_guest(log, d5, report["startup"]["guest"], profile, observer.MEDIA_SERVICES)
            report["media"] = dict(profile=profile, host=media_host(rows, status), guest=guest,
                                   limits="Guest windows span the previous scan start to this scan end. "
                                          "No lower bound on the first scan. Silence does not prove absence. "
                                          "Lifecycle events do not prove RUDI registration or USB playback.")
            if goals:
                identity = goals_profile(boot, status, overlay, config, report["startup"], observer)
                expiry = count(status.get("expires_us"))
                report["goals"] = dict(profile=identity, parallel_goals={"D44": 48, "D65": 16}.get(identity),
                                       lifetime_us=expiry - status["started_us"] if expiry is not None else None,
                                       host_window_us=[status["started_us"], status["host_us"]],
                                       probes=goals_probes(rows, status) if identity != "profile_mismatch" else None,
                                       limits="The profile identifies a configured bound, not observed concurrency. "
                                              "Probe windows and D43G coverage remain independent.")
        if copied and file_stamps() != before:
            raise ValueError("Snapshot changed during read")
    return report


def compare(baseline, target):
    def changes(key):
        a, b = baseline[key], target[key]
        if a is not None and b is not None:
            return {k: [a[k], b[k]] for k in a if a[k] != b[k]}

    old, new = baseline["largest_registry"], target["largest_registry"]
    delta = None
    if old and new:
        a, b = set(old["paths"]), set(new["paths"])
        delta = dict(removed=sorted(a - b), added=sorted(b - a))
    result = dict(baseline=baseline["boot"], boot=target["boot"], config=changes("config"),
                  d5=compare_d5(baseline.get("d5", {}), target.get("d5", {}), allow_prefix="startup" in baseline),
                  log_markers=changes("log_markers"), largest_registry=delta)
    if "startup" in baseline and "startup" in target:
        result["startup"] = compare_startup(baseline["startup"], target["startup"])
    if "goals" in baseline and "goals" in target:
        a, b = baseline["goals"], target["goals"]
        same_images = all(baseline["config"][key] == target["config"][key]
                          for key in ("qemu_sha256", "kernel_sha256", "usb_sha256"))
        matched = (a["profile"] == "D44" and b["profile"] == "D65" and same_images
                   and a["lifetime_us"] == b["lifetime_us"] == 600_000_000 and baseline["boot"] != target["boot"]
                   and a["host_window_us"][1] <= b["host_window_us"][0])
        result["goals"] = dict(matched_inputs=matched)
    return result


def summary(report):
    """Print observation spans, leaving individual probe bounds in the JSON report."""
    def reading(item):
        return f"{item['status']}/{item['items']}"

    def catalog(item):
        selected = item["selected_fm_khz"]
        return (f"registered={item['registered']} tuners={reading(item['tuners'])} "
                f"stations={reading(item['stations'])} lab_FM={item['virtual_fm']} usable={item['usable']}"
                + (f" selected_kHz={selected}" if selected is not None else ""))

    print("Host seconds from status.started_us, first probe start .. last end, n probes.")
    print("Responses show status/items. None means unknown. Radio usability covers catalog reads only.")
    for boot in report["boots"]:
        h, peak = boot["history"], boot["largest_registry"]
        largest = f"{peak['services']} in {peak['source']}" if peak else "unknown"
        print(f"\n{boot['boot']} {boot['config']['runtime']}  registry {h['registry_reads']}/{h['samples']} "
              f"series peak={h['peak_services']} largest={largest}")
        print(f"  KombiSync confirmed_s={boot['first_kombisync_confirmed_s']}  markers={boot['log_markers']}")
        d5 = boot.get("d5", {})
        if d5:
            print(f"  D5 {d5['status']} trace={d5.get('trace')} skipped={d5.get('skipped')}")
        if "counts" in d5:
            print(f"    valid={d5['valid_indices']} excluded={d5['excluded']} log counts={d5['counts']}")
            print(f"    backend cuts={d5['backend_cut']} publication with svc=U={d5['published_with_svc_u']}")
            print(f"    {d5['limits']}")
        if "startup" in boot:
            data = boot["startup"]
            guest = data["guest"]
            print(f"  Startup {data['scope']} host_s={data['host_probes_s']} CPU_60s={data['host_cpu']}")
            print(f"    D43G {guest['status']} guest_psi={guest.get('pressure')} excluded={guest.get('excluded')}")
            for item in guest.get("samples", []):
                if item["events"]:
                    print(f"    guest i={item['i']} uptime_cs={item['uptime_cs']} events={item['events']}")
            print(f"    resolutions={guest.get('resolutions')} {data['limits']}")
        if "media" in boot:
            data = boot["media"]
            guest = data["guest"]
            print(f"  Media host_s={data['host']['first_s']} profile={data['profile']}")
            print(f"    D62M {guest['status']} markers={guest.get('service_markers_seen')} "
                  f"valid={guest.get('valid_indices')} excluded={guest.get('excluded')}")
            for item in guest.get("samples", []):
                if item["events"] or item["usb_ready"]:
                    print(f"    guest i={item['i']} window_cs={item['window_cs']} "
                          f"usb_ready={item['usb_ready']} events={item['events']}")
            print(f"    {data['limits']}")
        if "goals" in boot:
            data = boot["goals"]
            probes = data["probes"] or {}
            print(f"  Goals {data['profile']} limit={data['parallel_goals']} probes={probes.get('status')} "
                  f"first_combined_pair={probes.get('first_combined_pair')}")
            for i, sample in enumerate(probes.get("samples", [])):
                msg = "unobserved"
                if sample["valid"]:
                    msg = (f"players={reading(sample['players'])} filebrowser={sample['filebrowser']} "
                           f"sources={reading(sample['sources'])} {catalog(sample['radio'])}")
                print(f"    K+{i} line={sample['line']} host_s={sample['interval_s']} {msg}")
            print(f"    {data['limits']}")
        for key in ("registry", "radio", "sources", "players"):
            for window in h["windows"][key]:
                value = window["value"]
                if value is None:
                    continue
                if key == "radio":
                    value = catalog(value)
                elif key != "registry":
                    value = f"registered={value['registered']} {reading(value)}"
                print(f"  {window['first_s'][0]:8.3f}..{window['last_s'][1]:8.3f} "
                      f"n={window['samples']:3} {key} {value}")
        for loss in h["registry_losses"] or []:
            print(f"  {loss['before_s']} -> {loss['after_s']} removed {loss['removed']}")
        for point in boot["snapshots"]:
            runs = ""
            if "run_endpoints_differ" in point:
                runs = f" run_endpoints={point['run_begin']}..{point['run_end']}"
                if point["run_endpoints_differ"]:
                    runs += " (ARM only, run changed)"
            print(f"  {point['file']} {point['interval_s'] or point['utc']} services={point['services']} "
                  f"sources={reading(point['sources'])} {catalog(point['radio'])}{runs}")
            if "usb_ready" in point:
                print("    " + " ".join(f"{key}={point[key]}" for key in (
                    "main_group_resolved", "main_group_usable", "main_active", "usb_ready",
                    "usb_player_usable", "usb_browser_usable", "display_ready")))
        if boot["missing"]:
            print("  Missing: " + ", ".join(boot["missing"]))
    for diff in report["comparisons"]:
        print(f"\n{diff['baseline']} -> {diff['boot']}  largest lists {diff['largest_registry']}")
        if diff.get("d5"):
            print(f"  D5 comparable samples {diff['d5']}")
        if "startup" in diff:
            pressure = diff["startup"]["guest_pressure"]
            print(f"  D43G comparable PSI indices={[p['indices'] for p in pressure] if pressure else None}")
        if "goals" in diff:
            print(f"  D44/D65 matched inputs={diff['goals']['matched_inputs']}")
        for field, (before, after) in diff["config"].items():
            if field == "git" or field.endswith("_sha256"):
                before, after = str(before)[:12], str(after)[:12]
            print(f"  {field} {before} -> {after}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--summary", action="store_true", help="Print a short terminal report instead of JSON")
    parser.add_argument("--startup", action="store_true", help="Include D43G, guest PSI and host milestones")
    parser.add_argument("--media", action="store_true", help="Include startup, D62M and media root observations")
    parser.add_argument("--goals", action="store_true", help="Compare closed D44 and D65 boots, including --media")
    parser.add_argument("--snapshot", action="store_true", help="Allow separate file-only copies with --startup")
    parser.add_argument("directory", nargs="+", type=Path)
    args = parser.parse_args()
    if args.snapshot and not (args.startup or args.media):
        parser.error("--snapshot requires --startup")
    try:
        boots = [analyze(path, startup=args.startup, media=args.media, goals=args.goals, allow_snapshot=args.snapshot)
                 for path in args.directory]
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError) as error:
        parser.error(str(error))
    report = dict(clock="host monotonic seconds from status.started_us, [probe start, probe end]",
                  windows="consecutive samples only, null means unobserved, errors do not prove removal",
                  radio_usable="/radio registered, nonempty tuner and station lists, three lab FM pairs",
                  limits="Neither source counts nor WAV verification confirm USB readiness or playback",
                  boots=boots, comparisons=[compare(boots[0], other) for other in boots[1:]])
    if args.summary:
        summary(report)
    else:
        print(json.dumps(report, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
