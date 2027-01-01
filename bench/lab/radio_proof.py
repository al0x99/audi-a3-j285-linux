"""Audit synthetic FM on a closed paired Linux run. Read-only, JSON to stdout.

Example: python3 -B lab/radio_proof.py L072 --boot A001
Exit 0 requires a catalog observation and a same-tuner retune, independently.
Exit 1 means insufficient evidence, 2 invalid input. All timestamps are host
CLOCK_MONOTONIC microseconds. The attachment probes precede the observation.
--usb-return adds an independent FM-to-USB verdict without changing the exit code.
"""
import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import re

if __package__:
    from . import media_scenario, registration as reg, retention
else:
    import media_scenario
    import registration as reg
    import retention


RUNS = Path(__file__).resolve().parents[1] / ".local-mmi/linux/runs"
ROUTE = ("target_id", "group_id", "source_id", "player_id")
PLAN = media_scenario.PLAN
PLANS = (PLAN, (*PLAN[:4], "fm 1", *PLAN[4:]))
# Use one scenario readback budget for both the update-to-state delay and
# the maximum age of the previous station when the next command is issued.
FRESH_US = 6_000_000


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def load(path):
    with retention.reader(path) as stream:
        return json.load(stream)


def ordered(*stamps):
    return all(reg.count(t) is not None for t in stamps) and all(a <= b for a, b in zip(stamps, stamps[1:]))


def catalog(row):
    """Require one coherent bench.probe list. Never use a previous registry or a D3 count."""
    paths = reg.paths(row)
    checks = row.get("checks", {})
    if (not paths or row["registry"] != sorted(paths) or not {"/kombisync", "/entertainmentcontrol"} <= paths
            or any(not isinstance(checks.get(k), dict) or checks[k].get("error") for k in (reg.TUNERS, reg.STATIONS))):
        return dict(state="unobserved")
    radio = reg.radio(checks, "/radio" in paths)
    stations = checks[reg.STATIONS].get("FM")
    codes = [checks[key].get("status") for key in (reg.TUNERS, reg.STATIONS)]
    state = "unobserved"
    if not all(type(c) is int for c in codes):
        return dict(state="unobserved")
    if radio["registered"] is False:
        if codes == [400, 400]:
            state = "absent"
    elif codes == [200, 200]:
        if radio["tuners"]["items"] == 0 or radio["stations"]["items"] == 0:
            state = "empty"
        elif (radio["usable"] is True and isinstance(stations, list)
              and len(stations) <= radio["stations"]["items"]
              and all(isinstance(s, dict) and type(s.get("frequencyKhz")) is int
                      and type(s.get("isSelected")) is bool for s in stations)
              and len({s["frequencyKhz"] for s in stations}) == len(stations)
              and all(sum(s.get("name") == f"Rai Radio {i}" for s in stations) == 1 for i in (1, 2, 3))):
            state = "catalog"
    else:
        state = "not_ready"
    selected = radio["selected_fm_khz"]
    return dict(state=state, registered=radio["registered"], tuners=radio["tuners"], stations=radio["stations"],
                selected_khz=selected[0] if state == "catalog" and len(selected) == 1 else None)


def registries(arm, directory, status, start, stop):
    """Keep the pre-launch checks and the supervisor's in-run probes separate."""
    checks = arm["confirmations"]
    require(len(checks) == 3 and checks[-1] == arm["check"], "Incomplete ARM confirmations")
    previous = status["started_us"]
    initial = []
    for row in checks:
        require(row["ready"] is True and ordered(previous, row["start_us"], row["host_us"], arm["attached_us"]),
                "Foreign or unordered attachment probe")
        initial.append(dict(start_us=row["start_us"], end_us=row["host_us"], **catalog(row)))
        previous = row["host_us"]
    require(arm["attached_us"] - previous <= 1_000_000, "Stale attachment probe")
    previous = status["started_us"]
    states, readings = Counter(), []
    with retention.reader(directory / "services.jsonl") as stream:
        for line, raw in enumerate(stream, 1):
            require(raw.endswith(b"\n"), "Truncated supervisor history")
            row = json.loads(raw)
            require(ordered(previous, row["start_us"], row["host_us"], status["host_us"]),
                    "Unordered supervisor history")
            previous = row["host_us"]
            if start <= row["start_us"] and previous <= stop:
                result = catalog(row)
                states[result["state"]] += 1
                if result["state"] == "catalog":
                    readings.append(dict(line=line, start_us=row["start_us"], end_us=previous, **result))
    require(previous == status["checked_us"], "Incomplete supervisor history")
    return dict(attachment=initial, catalog_at_attachment=all(p["state"] == "catalog" for p in initial),
                in_run_counts=states, in_run_catalog=readings)


def session(root, expected, *, diagnostics=None):
    retention.check_run(root)
    args = load(root / "experiment.json")["args"]
    arm = load(root / "arm.json")
    boot = arm["boot"]
    require(re.fullmatch(r"A[0-9]{3,5}", boot) and boot == args["attach"] and (not expected or boot == expected)
            and root.name == args["name"], "Run and ARM boot disagree")
    directory = root.parent.parent / "p" / boot
    status = load(directory / "status.json")
    attached = arm["status"]
    require(status["phase"] == "closed" and status["boot"] == boot and attached["phase"] != "closed"
            and type(status["birth"]) in (int, float) and 0 < status["birth"] < float("inf")
            and all(status[k] == attached[k] for k in ("boot", "birth", "started_us", "pid", "supervisor")),
            "Unclosed or unrelated ARM session")
    with retention.reader(directory / "boot.json") as stream:
        raw = stream.read()
    record = json.loads(raw)
    require(arm["provenance"] == sha256(raw).hexdigest() and record["boot"] == boot
            and record["supervisor"] == status["supervisor"], "ARM provenance mismatch")
    browser = load(root / "browser.json")
    require(browser["run"] == root.name and browser["running"] is False and browser["instance"]
            and browser["source"] == "P3853 BrowserFpk" and not browser.get("error"), "Missing closed MMI instance")
    host = load(root / "host.json")
    require(isinstance(host, list) and all(isinstance(row, list) and len(row) == 2 for row in host),
            "Malformed host.json markers")
    starts = [t for t, key in host if key == "qemu.launch"]
    stops = [t for t, key in host if key == "observation.end"]
    require(len(starts) == 1, f"Expected one qemu.launch in host.json, got {len(starts)}")
    require(len(stops) <= 1, f"Expected one observation.end in host.json, got {len(stops)}")
    gap = observation_issue(root, browser, bool(stops))
    if gap:
        if diagnostics is not None:
            diagnostics["observation"] = gap
        if not stops:
            raise ValueError(f"Missing observation.end in host.json ({gap['status']} observation)")
        raise ValueError(gap.get("exit_issue") or f"Launcher exit {gap['exit_code']} conflicts with observation.end")
    start, stop = starts[0], stops[0]
    with retention.reader(root / "lifecycle.trace") as stream:
        origin = int(stream.readline().split()[1])
        stream.seek(-128, 2)
        end = int(stream.read().splitlines()[-1].split()[1])
    require(ordered(record["started_us"], status["started_us"], attached["host_us"], arm["attached_us"],
                    start, origin, stop, status["host_us"]) and stop <= end
            and ordered(start, browser["started_us"], stop, browser["stopped_us"]), "Session clocks disagree")
    return dict(boot=boot, instance=browser["instance"], start_us=start, stop_us=stop,
                catalog=registries(arm, directory, status, start, stop))


def active(sample, source):
    return (sample.get("source") == source and sample.get("group") == ("TUNER" if source == "FM" else "MEDIA")
            and sample.get("sourceState") == sample.get("activationState") == "ACTIVE"
            and reg.count(sample.get("deviceIndex")) == 0
            and all(isinstance(sample.get(k), str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,90}", sample[k])
                    for k in ROUTE))


def check_step(step, previous, finish):
    """Bind each recorded write attempt to its operation and subsequent reads."""
    issue, control, confirmed = (step[k] for k in ("issue_us", "control_end_us", "confirmed_us"))
    require(step["confirmed"] is True and step["operations"] and step["control"] in ("returned", "timeout")
            and ordered(previous, issue, control, confirmed, finish),
            "Unconfirmed or unordered scenario step")
    cursor = issue
    for op, stamp in zip(step["operations"], step["write_attempts_us"], strict=True):
        require(ordered(cursor, op["started_us"], stamp, op["finished_us"], control)
                and op["command"] == "update" and op["response"] in ("accepted", "timeout"),
                "Missing or inconsistent RUDI write")
        cursor = op["finished_us"]
    samples = step["samples"]
    require(len(samples) == (1 if step["command"].startswith("fm ") else 2)
            and ordered(control, *(s["host_us"] for s in samples), confirmed)
            and samples[0]["host_us"] > control, "Stale or missing readback")
    return confirmed


def station(step, prior, last_fm):
    sample, = step["samples"]
    previous = prior["samples"][-1]
    number = int(step["command"].split()[1])
    route = active(sample, "FM")
    selected = sample.get("isSelected") is True
    frequency = reg.count(sample.get("frequencyKhz"))
    name = sample.get("name")
    writes = step["operations"]
    update = writes[-1]
    target = "/targets/" + sample["target_id"]
    source = "/sources/" + sample["source_id"]
    accepted = (update["service"] == "/radio" and update["response"] == "accepted"
                and update["path"] == "/tuners/" + sample["player_id"]
                and len({o["path"] for o in writes}) == len(writes)
                and all(o["service"] == "/entertainmentcontrol" and o["path"] in (target, source)
                        for o in writes[:-1]))
    age = sample["host_us"] - update["finished_us"]
    fresh = 0 < age <= FRESH_US and step["confirmed_us"] - step["control_end_us"] <= FRESH_US
    try:
        media_scenario.verify("fm", number, [sample], None)
        metadata = True
    except (RuntimeError, KeyError):
        metadata = False
    matched = route and accepted and fresh and metadata and step["control"] == "returned"
    adjacent = 0 < step["issue_us"] - previous["host_us"] <= FRESH_US
    prior_write = prior["operations"][-1]
    switched = (matched and adjacent and active(previous, "USB") and previous["target_id"] == sample["target_id"]
                and prior_write["service"] == "/media" and prior_write["response"] == "accepted"
                and prior_write["path"] == "/players/" + previous["player_id"]
                and any(o["path"] == target and o["response"] == "accepted" for o in writes[:-1]))
    retuned = bool(matched and adjacent and last_fm and last_fm["intent_matches_state"] and len(writes) == 1
                   and update["started_us"] - previous["host_us"] <= FRESH_US
                   and all(sample[k] == previous[k] for k in ROUTE) and frequency != previous["frequencyKhz"])
    return dict(command=step["command"], issue_us=step["issue_us"], tuner_id=sample["player_id"],
                update_path=update["path"], update_start_us=update["started_us"], previous_us=previous["host_us"],
                update_end_us=update["finished_us"], readback_us=sample["host_us"], update_accepted=accepted,
                fresh=fresh, active_main_fm=route, selected=selected, frequency_khz=frequency,
                station_name=name, name_matches=name == f"Rai Radio {number}",
                frequency_matches=frequency == 90000 + 1000 * number, intent_matches_state=matched,
                usb_to_fm=switched, retuned=retuned, previous_khz=previous.get("frequencyKhz") if retuned else None)


def audit_take(data, take, session, previous):
    plan = tuple(data["plan"])
    records = data["records"]
    require(data["scenario"] == "D" and data["run"] == session["run"] and data["instance"] == session["instance"]
            and data["clock"] == "CLOCK_MONOTONIC" and reg.count(data.get("take", 1)) == take
            and ordered(previous, data["started_us"], data["finished_us"], session["stop_us"])
            and plan in PLANS and tuple(s["command"] for s in records) == plan[:len(records)],
            "Foreign or inconsistent media scenario")
    result = dict(take=take, status=data["status"], script_sha256=data.get("script_sha256"), fm=[])
    if data["status"] == "interrupted":
        return result
    require(data["status"] == "confirmed" and not data.get("error") and len(records) == len(plan),
            "Incomplete scenario")
    cursor, prior, last_fm = data["started_us"], None, None
    for step in records:
        cursor = check_step(step, cursor, data["finished_us"])
        if step["command"].startswith("fm "):
            last_fm = station(step, prior, last_fm)
            result["fm"].append(last_fm)
        else:
            last_fm = None
        prior = step
    return result


def usb_evidence(records, stations):
    """Audit the final transition within one complete, time-ordered scenario D."""
    prior, step = records[-2:]
    fm, = prior["samples"]
    first, last = step["samples"]
    prefix = records[:-1 - len(stations)]
    require(stations and stations[-1]["intent_matches_state"] and stations[-1]["readback_us"] == fm["host_us"]
            and all(s["samples"][0]["target_id"] == first["target_id"] for s in records[len(prefix):-1]),
            "Missing a confirmed FM selection on the same MAIN target")

    # A player ID alone cannot distinguish a different group or USB device.
    history = [row for s in prefix for row in s["samples"]]
    require(all(active(row, "USB") and all(row[k] == first[k] for k in ROUTE)
                for row in (*history, first, last)), "USB route changed or inactive")
    target = ("/entertainmentcontrol", "/targets/" + first["target_id"])
    source = ("/entertainmentcontrol", "/sources/" + first["source_id"])
    player = ("/media", "/players/" + first["player_id"])
    writes = step["operations"]
    paths = [(op["service"], op["path"]) for op in writes]
    require(step["control"] == "returned" and paths in ([target, player], [target, source, player])
            and all(op["response"] == "accepted" for op in writes),
            "Unconfirmed or ambiguous MAIN or USB player update")

    # Scenario D waits 2.4 s between USB reads. Each read includes two route checks.
    gap = last["host_us"] - first["host_us"]
    require(0 < writes[0]["started_us"] - fm["host_us"] <= FRESH_US
            and 0 < first["host_us"] - writes[-1]["finished_us"] <= FRESH_US
            and 2_400_000 <= gap <= 2_400_000 + FRESH_US
            and step["confirmed_us"] - last["host_us"] <= FRESH_US
            and step["confirmed_us"] - step["control_end_us"] <= 2_400_000 + 2 * FRESH_US,
            "Stale FM or USB observations or missing USB dwell")
    # MediaLab reports the 15.997 s WAV's duration in whole seconds.
    for pair in (prefix[-1]["samples"], step["samples"]):
        require(all(row.get("fileName") == "TRACK07.WAV"
                    and reg.count(row.get("numberOfPlayviewListEntries")) == 10
                    and reg.count(row.get("playviewListEntryIndex")) == 6
                    and reg.count(row.get("totalPlayTime")) == 15
                    and reg.count(row.get("currentPlaytime")) is not None
                    and row["currentPlaytime"] <= row["totalPlayTime"] for row in pair),
                "Unexpected USB track, queue or position")
        media_scenario.verify("usb", 7, pair, None)
    require(first["currentPlaytime"] <= (first["host_us"] - writes[-1]["started_us"]) / 1e6 + 1,
            "USB position inconsistent with a fresh selection")
    return dict(status="verified", fm_khz=fm["frequencyKhz"], fm_us=fm["host_us"],
                route={k: first[k] for k in (*ROUTE, "group", "source", "deviceIndex")},
                playback=first["playbackState"], index=first["playviewListEntryIndex"],
                entries=first["numberOfPlayviewListEntries"], target_accepted_us=writes[0]["finished_us"],
                player_accepted_us=writes[-1]["finished_us"], file=first["fileName"],
                readback_us=[first["host_us"], last["host_us"]],
                position_s=[first["currentPlaytime"], last["currentPlaytime"]])


def scenario_files(root):
    files = {}
    for path in root.glob("media-scenario*.json"):
        match = re.fullmatch(r"media-scenario(?:-([1-9][0-9]?))?\.json", path.name)
        require(match, "Unknown scenario filename")
        take = int(match[1] or 1)
        require(take not in files, "Duplicate scenario")
        files[take] = path
    return files


def observation_issue(root, browser, has_end):
    """Report declarations only. Browser and trace shutdown cannot close a missing host window."""
    result = dict(status="incomplete", exit_code=None, reported_takes=[])
    try:
        code = reg.count(load(root.parent.parent / f"{root.name}.exit"))
        require(code is not None and code <= 255, "Invalid exit code")
        result["exit_code"] = code
        if code in (129, 130, 143):  # Launcher convention for HUP, INT and TERM.
            result["status"] = "interrupted"
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        result["exit_issue"] = "Unreadable launcher exit"
    if not has_end:
        result["missing"] = "observation.end"
    elif result["status"] != "interrupted" and "exit_issue" not in result:
        return None
    try:
        files = scenario_files(root)
    except (OSError, ValueError) as error:
        result["scenario_issue"] = str(error)
        return result
    for take, path in sorted(files.items()):
        row = dict(take=take, file=path.name)
        result["reported_takes"].append(row)
        try:
            data = load(path)
            require(data["run"] == root.name and data["instance"] == browser["instance"] and data["scenario"] == "D"
                    and reg.count(data.get("take", 1)) == take and data["clock"] == "CLOCK_MONOTONIC"
                    and data["status"] in ("running", "interrupted", "confirmed")
                    and isinstance(data["records"], list), "Unbound scenario declaration")
            row.update(reported_status=data["status"], records=len(data["records"]))
        except (OSError, ValueError, TypeError, KeyError):
            row["issue"] = "Unreadable or unrelated scenario declaration"
    return result


def analyze(root, expected=None, *, usb_return=False):
    root = Path(root)
    if len(root.parts) == 1 and re.fullmatch(r"L[0-9]{3,5}", root.name):
        root = RUNS / root
    report = dict(run=root.name, status="invalid", clock="CLOCK_MONOTONIC", audio_pcm="not_observed",
                  a1_pixels="not_observed", max_age_us=FRESH_US,
                  scope="P3853 with synthetic RadioLab. Scenario D records method outcomes and MAIN readback. "
                        "Raw RUDI envelopes are unavailable. Catalog and retune have separate observation times.")
    try:
        report.update(session(root, expected, diagnostics=report))
        files = scenario_files(root)
        cursor, attempts, returns = report["start_us"], [], []
        for take, path in sorted(files.items()):
            trial = load(path)
            attempts.append(audit_take(trial, take, report, cursor))
            if usb_return:
                try:
                    require(trial["status"] == "confirmed", "Interrupted scenario")
                    evidence = usb_evidence(trial["records"], attempts[-1]["fm"])
                except (ValueError, RuntimeError, TypeError, KeyError) as error:
                    evidence = dict(status="insufficient", reason=str(error))
                returns.append(dict(take=take, **evidence))
            cursor = trial["finished_us"]
        fm = [item for attempt in attempts for item in attempt["fm"]]
        catalogs = report["catalog"]
        catalog_seen = catalogs["catalog_at_attachment"] or bool(catalogs["in_run_catalog"])
        changes = sum(item["retuned"] for item in fm)
        report.update(status="verified" if catalog_seen and changes else "insufficient", takes=attempts,
                      matched_readbacks=sum(item["intent_matches_state"] for item in fm),
                      usb_to_fm=sum(item["usb_to_fm"] for item in fm), same_tuner_changes=changes)
        if usb_return:
            verified = [row["take"] for row in returns if row["status"] == "verified"]
            report["usb_return"] = dict(status="verified" if verified else "insufficient",
                                        verified_takes=verified, takes=returns)
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError) as error:
        report["error"] = str(error)
        if usb_return:
            report["usb_return"] = dict(status="invalid", verified_takes=[], takes=[])
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--boot", help="Require the named ARM boot")
    parser.add_argument("--usb-return", action="store_true", help="Also audit FM to USB 7 independently per take")
    args = parser.parse_args()
    result = analyze(args.run, args.boot, usb_return=args.usb_return)
    print(json.dumps(result, indent=2, allow_nan=False))
    raise SystemExit({"verified": 0, "insufficient": 1, "invalid": 2}[result["status"]])
